# -*- coding: utf-8 -*-
"""
Vigilante de horas para licencia de conducir.

Cada pocos minutos abre la pagina de solicitud de hora, hace la misma consulta
que el boton "Aceptar" y mira la respuesta:

  - "NO HAY DISPONIBILIDAD..."  -> sigue esperando
  - la pagina no responde       -> esta caida, sigue esperando
  - cualquier otra cosa         -> ALARMA (sonido + abre la pagina + telefono)

No reserva nada: solo avisa. La hora la tomas tu en el navegador.
Solo usa Python, sin instalar nada mas.
"""
import argparse
import configparser
import ctypes
import datetime
import html.parser
import http.cookiejar
import os
import random
import re
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

AQUI = os.path.dirname(os.path.abspath(__file__))
SIN_HORAS = "NO HAY DISPONIBILIDAD"
NAVEGADOR = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
PAGINA_DE_ERROR = re.compile(
    r"server error in|runtime error|error de servidor|service unavailable|"
    r"bad gateway|gateway time-?out", re.I)
# lo que eliges -> (valor que usa la pagina, nombre)
TRAMITES = {
    "1": ("1", "Primera licencia"),
    "2": ("0", "Renovación comunal"),
    "3": ("2", "Renovación no comunal"),
}


# ---------------------------------------------------------------- configuracion

class Config:
    def __init__(self, ruta):
        self.ruta = ruta
        self.url = ""
        self.rut = ""
        self.tramite = "1"
        self.cada = 120
        self.ntfy = ""

    def cargar(self):
        ini = configparser.ConfigParser(interpolation=None)
        if not ini.read(self.ruta, encoding="utf-8"):
            return False
        s = ini["alerta"] if ini.has_section("alerta") else {}
        self.url = s.get("url", "").strip()
        self.rut = s.get("rut", "").strip()
        self.tramite = s.get("tramite", "1").strip()
        self.cada = max(60, int(s.get("cada_segundos", "120") or 120))
        self.ntfy = s.get("telefono_ntfy", "").strip()
        return bool(self.url and self.rut)

    def guardar(self):
        ini = configparser.ConfigParser(interpolation=None)
        ini["alerta"] = {
            "url": self.url,
            "rut": self.rut,
            "tramite": self.tramite,
            "cada_segundos": str(self.cada),
            "telefono_ntfy": self.ntfy,
        }
        with open(self.ruta, "w", encoding="utf-8") as f:
            ini.write(f)


def limpiar_rut(rut):
    """Acepta el RUT con o sin puntos y con o sin guion."""
    rut = rut.strip().replace(".", "").replace(" ", "").upper()
    if "-" not in rut and len(rut) >= 8:
        rut = rut[:-1] + "-" + rut[-1]
    return rut


def rut_valido(rut):
    m = re.fullmatch(r"(\d{7,8})-([\dK])", rut)
    if not m:
        return False
    suma, factor = 0, 2
    for d in reversed(m.group(1)):
        suma += int(d) * factor
        factor = 2 if factor == 7 else factor + 1
    resto = 11 - suma % 11
    dv = "0" if resto == 11 else "K" if resto == 10 else str(resto)
    return dv == m.group(2)


def configurar(cfg):
    print()
    print("=== Configuración (se hace una sola vez) ===")
    print()
    while not cfg.url:
        url = input("1) Pega la dirección de la página donde se escribe el RUT:\n   > ").strip()
        if url.lower().startswith(("http://", "https://")):
            cfg.url = url
            break
        print("   Tiene que empezar con http:// o https://  (cópiala de la barra del navegador)")
    print("1) Página a vigilar: " + cfg.url.split("?")[0])
    while True:
        rut = input("2) RUT de quien necesita la hora (con o sin guion):\n   > ")
        rut = limpiar_rut(rut)
        if rut_valido(rut):
            cfg.rut = rut
            break
        print("   Ese RUT no es válido, revisa el número y el dígito verificador.")
    while True:
        print("3) Trámite:")
        for k, (_, nombre) in TRAMITES.items():
            print(f"     {k} = {nombre}")
        t = input("   > ").strip()
        if t in TRAMITES:
            cfg.tramite = TRAMITES[t][0]
            break
    print("4) ¿Quieres que también avise al teléfono? (s/n)")
    if input("   > ").strip().lower().startswith("s"):
        cfg.ntfy = cfg.ntfy or "licencia-" + secrets.token_hex(5)
        print()
        print("   En el teléfono: instala la app gratis  ntfy  (Play Store / App Store),")
        print("   toca  +  (suscribirse a un tema) y escribe exactamente este tema:")
        print()
        print("        " + cfg.ntfy)
        print()
        input("   Cuando lo tengas listo presiona Enter (llegará un aviso de prueba)... ")
        ok = avisar_telefono(cfg, "Prueba: el vigilante de la hora de licencia quedó conectado.")
        print("   Aviso de prueba enviado." if ok else "   No se pudo enviar el aviso de prueba (¿hay internet?).")
    else:
        cfg.ntfy = ""
    cfg.guardar()
    print()
    print("Listo, guardado en config.ini")
    print()


# ---------------------------------------------------------------- leer la pagina

class Pagina(html.parser.HTMLParser):
    """Saca del HTML el formulario (campos ocultos incluidos) y el texto visible."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.accion = None
        self.campos = {}
        self.campo_rut = None
        self.campo_tramite = None
        self.opciones = []
        self.boton = None
        self.texto = []
        self._select = None
        self._oculto = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self._oculto += 1
        elif tag == "form" and self.accion is None:
            self.accion = a.get("action") or ""
        elif tag == "input":
            nombre = a.get("name")
            tipo = (a.get("type") or "text").lower()
            if not nombre or tipo in ("submit", "button", "image", "checkbox", "radio", "file"):
                return
            self.campos[nombre] = a.get("value") or ""
            if nombre.lower().endswith("txtrut"):
                self.campo_rut = nombre
        elif tag == "select":
            self._select = a.get("name")
            if self._select and self._select.lower().endswith("cbotipotramite"):
                self.campo_tramite = self._select
        elif tag == "option" and self._select:
            valor = a.get("value") or ""
            if self._select == self.campo_tramite:
                self.opciones.append(valor)
            if self._select not in self.campos or "selected" in a:
                self.campos[self._select] = valor
        elif tag == "a":
            m = re.search(r"__doPostBack\('([^']*BtnAceptar)'", a.get("href") or "")
            if m:
                self.boton = m.group(1)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._oculto = max(0, self._oculto - 1)
        elif tag == "select":
            self._select = None

    def handle_data(self, data):
        if not self._oculto:
            t = " ".join(data.split())
            if t:
                self.texto.append(t)


def leer(html_texto):
    p = Pagina()
    try:
        p.feed(html_texto)
        p.close()
    except Exception:
        pass
    return p


def pedir(navegador, url, datos=None, referer=None):
    cuerpo = urllib.parse.urlencode(datos).encode("utf-8") if datos is not None else None
    req = urllib.request.Request(url, data=cuerpo)
    if referer:
        req.add_header("Referer", referer)
    with navegador.open(req, timeout=25) as r:
        crudo = r.read()
        juego = r.headers.get_content_charset() or "utf-8"
        return r.geturl(), crudo.decode(juego, "replace")


# --- conexion segura -------------------------------------------------------
# El servidor de la pagina no envia su certificado intermedio. Los navegadores
# lo bajan solos desde la direccion que viene escrita en el propio certificado;
# aqui se hace lo mismo. La verificacion NO se apaga: el intermedio solo sirve
# si encadena con una autoridad raiz en la que Windows ya confia.

CONEXION = ssl.create_default_context()
CONEXION.verify_flags &= ~getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
OID_EMISOR = bytes.fromhex("2b06010505073002")  # "caIssuers"


def _tlv(b, i):
    """Lee un elemento DER en la posicion i: (inicio del valor, fin)."""
    largo, j = b[i + 1], i + 2
    if largo & 0x80:
        n = largo & 0x7F
        largo, j = int.from_bytes(b[j:j + n], "big"), j + n
    return j, j + largo


def _autofirmado(der):
    """True si el certificado es una raiz (emisor == sujeto). Esas nunca se agregan."""
    p, _ = _tlv(der, 0)          # Certificate
    p, _ = _tlv(der, p)          # TBSCertificate
    if der[p] == 0xA0:           # version
        p = _tlv(der, p)[1]
    p = _tlv(der, p)[1]          # numero de serie
    p = _tlv(der, p)[1]          # algoritmo
    fin = _tlv(der, p)[1]
    emisor, p = der[p:fin], fin
    p = _tlv(der, p)[1]          # validez
    return emisor == der[p:_tlv(der, p)[1]]


def completar_cadena(url):
    """Baja el o los certificados intermedios que el servidor no envia."""
    try:
        partes = urllib.parse.urlsplit(url)
        if partes.scheme != "https":
            return False
        pem = ssl.get_server_certificate((partes.hostname, partes.port or 443), timeout=20)
        der, agregado = ssl.PEM_cert_to_DER_cert(pem), False
        for _ in range(3):
            i = der.find(OID_EMISOR)
            if i < 0 or der[i + 8] != 0x86 or der[i + 9] >= 0x80:
                break
            enlace = der[i + 10:i + 10 + der[i + 9]].decode("ascii")
            if not enlace.lower().startswith("http://"):
                break
            with urllib.request.urlopen(enlace, timeout=20) as r:
                crudo = r.read(200000)
            der = ssl.PEM_cert_to_DER_cert(crudo.decode("ascii")) if b"-----BEGIN" in crudo else crudo
            if _autofirmado(der):
                break
            CONEXION.load_verify_locations(cadata=der)
            agregado = True
        return agregado
    except Exception:
        return False


def fallo_de_certificado(e):
    return isinstance(getattr(e, "reason", e), ssl.SSLCertVerificationError)


def pedir_raices_a_windows(url):
    """Windows instala sus autoridades raiz recien cuando el propio Windows visita
    un sitio que las usa. Se le hace abrir la portada (sin enviar ningun dato) y
    se vuelven a leer las autoridades de confianza."""
    partes = urllib.parse.urlsplit(url)
    if os.name != "nt" or not re.fullmatch(r"[A-Za-z0-9.-]+", partes.hostname or ""):
        return
    try:
        import subprocess
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 25 -Uri 'https://%s/' | Out-Null } catch {}"
             % partes.hostname],
            timeout=60, capture_output=True, creationflags=0x08000000)
        CONEXION.load_default_certs()
    except Exception:
        pass


def abrir(navegador, url):
    """Abre la pagina; si falla solo por el certificado, lo repara y reintenta."""
    for reparar in (completar_cadena, pedir_raices_a_windows):
        try:
            return pedir(navegador, url)
        except Exception as e:
            if not fallo_de_certificado(e):
                raise
        reparar(url)
    return pedir(navegador, url)


def motivo(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"error {e.code} del servidor"
    if isinstance(e, urllib.error.URLError):
        return f"no hay conexión con el sitio ({e.reason})"
    return f"{type(e).__name__}: {e}"


def revisar(cfg):
    """Una consulta completa. Devuelve (estado, detalle).

    estado: 'sin_horas' | 'caida' | 'avisar'
    """
    navegador = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=CONEXION),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    navegador.addheaders = [("User-Agent", NAVEGADOR), ("Accept-Language", "es-CL,es;q=0.9")]

    try:
        url1, html1 = abrir(navegador, cfg.url)
    except Exception as e:
        return "caida", motivo(e)
    p1 = leer(html1)
    if not (p1.campo_rut and p1.campo_tramite):
        if SIN_HORAS in html1.upper():
            return "sin_horas", ""
        return "caida", "la página abre pero no muestra el formulario del RUT"
    if cfg.tramite not in p1.opciones:
        return "caida", "el trámite elegido no aparece en la lista de la página"

    datos = dict(p1.campos)
    datos[p1.campo_rut] = cfg.rut
    datos[p1.campo_tramite] = cfg.tramite
    datos["__EVENTTARGET"] = p1.boton or p1.campo_rut.rsplit("$", 1)[0] + "$BtnAceptar"
    datos["__EVENTARGUMENT"] = ""
    try:
        url2, html2 = pedir(navegador, urllib.parse.urljoin(url1, p1.accion or ""), datos, referer=url1)
    except Exception as e:
        return "caida", "al consultar: " + motivo(e)

    try:
        with open(os.path.join(os.path.dirname(cfg.ruta), "ultima_respuesta.html"), "w", encoding="utf-8") as f:
            f.write(html2)
    except OSError:
        pass

    if SIN_HORAS in html2.upper():
        return "sin_horas", ""
    p2 = leer(html2)
    if "error" in url2.lower() or PAGINA_DE_ERROR.search(" ".join(p2.texto)):
        return "caida", "al consultar, la página devolvió un error"

    misma = urllib.parse.urlsplit(url1).path.lower() == urllib.parse.urlsplit(url2).path.lower()
    if misma and p2.campo_rut:
        antes = set(p1.texto)
        nuevo = [t for t in p2.texto if t not in antes][:5]
        dijo = " / ".join(nuevo) if nuevo else "(no mostró ningún mensaje)"
        return "avisar", "La página ya NO dice 'no hay disponibilidad'. Ahora dice: " + dijo
    return "avisar", "La página AVANZÓ al paso siguiente: puede haber horas. ¡Entra ahora!"


# ---------------------------------------------------------------- avisos

def ahora():
    return datetime.datetime.now().strftime("%d-%m %H:%M:%S")


def registrar(cfg, texto):
    linea = f"[{ahora()}] {texto}"
    print("\r" + " " * 78 + "\r" + linea, flush=True)
    try:
        with open(os.path.join(os.path.dirname(cfg.ruta), "registro.txt"), "a", encoding="utf-8") as f:
            f.write(linea + "\n")
    except OSError:
        pass


def avisar_telefono(cfg, texto):
    """Aviso al telefono por ntfy. Nunca manda datos personales, solo el texto fijo."""
    if not cfg.ntfy:
        return False
    try:
        req = urllib.request.Request(
            "https://ntfy.sh/" + urllib.parse.quote(cfg.ntfy, safe=""),
            data=texto.encode("utf-8"),
            headers={"Title": "Hora licencia de conducir", "Priority": "urgent", "Tags": "rotating_light"})
        with urllib.request.urlopen(req, timeout=15):
            return True
    except Exception:
        return False


def alarma(cfg, detalle, max_segundos=900, real=True):
    """Suena hasta que presiones una tecla (o 15 minutos)."""
    registrar(cfg, "*** AVISO *** " + detalle)
    if real:
        avisar_telefono(cfg, "Puede haber horas para la licencia. Entra YA a la página.")
        try:
            webbrowser.open(cfg.url)
        except Exception:
            pass
    print()
    print("  ############################################################")
    print("  #   REVISA LA PÁGINA AHORA  (ya se abrió en el navegador)   #")
    print("  #   Presiona cualquier tecla aquí para silenciar la alarma  #")
    print("  ############################################################")
    print(flush=True)
    try:
        import msvcrt
        import winsound
    except ImportError:
        msvcrt = winsound = None
    fin = time.time() + max_segundos
    while time.time() < fin:
        if real and winsound:
            winsound.Beep(1900, 350)
            winsound.Beep(1300, 350)
            time.sleep(0.15)
        else:
            time.sleep(0.2)
        if msvcrt and msvcrt.kbhit():
            msvcrt.getch()
            break


def no_dormir():
    """Pide a Windows que no suspenda el equipo mientras el vigilante esta abierto."""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
    except Exception:
        pass


def vigilar(cfg):
    no_dormir()
    nombre = next((n for v, n in TRAMITES.values() if v == cfg.tramite), cfg.tramite)
    print(f"Vigilando: {cfg.url}")
    print(f"Trámite: {nombre}  |  revisa cada {cfg.cada // 60} min {cfg.cada % 60} s"
          f"  |  teléfono: {'sí' if cfg.ntfy else 'no'}")
    print("Deja esta ventana abierta (puedes minimizarla). Para detener: ciérrala.")
    print()
    textos = {"sin_horas": "Sin horas por ahora", "caida": "Página caída"}
    anterior, veces = None, 0
    while True:
        veces += 1
        try:
            estado, detalle = revisar(cfg)
        except Exception as e:  # nunca se cae por un error inesperado
            estado, detalle = "caida", "error inesperado: " + motivo(e)
        if estado == "avisar":
            if anterior != "avisar":
                alarma(cfg, detalle)
        elif estado != anterior:
            registrar(cfg, textos[estado] + (f" ({detalle})" if detalle else "") + ". Sigo atento...")
        resumen = {"sin_horas": "sin horas", "caida": "página caída", "avisar": "¡REVISA LA PÁGINA!"}[estado]
        print(f"\r  Última revisión {ahora()} — {resumen} (revisión nº {veces})".ljust(78), end="", flush=True)
        anterior = estado
        time.sleep(cfg.cada + random.uniform(0, 15))


def nube():
    """Una sola revision, para un servidor que la repite cada pocos minutos.

    No hay PC ni ventana: los datos llegan por variables de entorno y el unico
    aviso es al telefono. En pantalla solo se escribe el estado, nunca datos.
    """
    cfg = Config(os.path.join(AQUI, "config.ini"))
    cfg.url = os.environ.get("HORA_URL", "").strip()
    cfg.rut = limpiar_rut(os.environ.get("HORA_RUT", ""))
    cfg.tramite = os.environ.get("HORA_TRAMITE", "1").strip() or "1"
    cfg.ntfy = os.environ.get("HORA_NTFY", "").strip()
    if os.environ.get("HORA_CONEXION", "").strip() == "1":
        # Solo abre la pagina (no envia nada) para saber si el sitio responde desde aqui.
        navegador = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=CONEXION),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        navegador.addheaders = [("User-Agent", NAVEGADOR), ("Accept-Language", "es-CL,es;q=0.9")]
        try:
            pagina = leer(abrir(navegador, cfg.url)[1])
        except Exception as e:
            print("conexion: el sitio NO responde desde aqui |", motivo(e))
            return 1
        hay = bool(pagina.campo_rut and pagina.campo_tramite)
        print("conexion: el sitio responde | formulario:", "encontrado" if hay else "NO encontrado")
        return 0 if hay else 1
    if not (cfg.url and cfg.ntfy and rut_valido(cfg.rut)):
        print("Faltan datos: HORA_URL, HORA_RUT (valido) y HORA_NTFY son obligatorios.")
        return 2
    if os.environ.get("HORA_PRUEBA", "").strip() == "1":
        ok = avisar_telefono(cfg, "Prueba: el vigilante en la nube quedó conectado a este teléfono.")
        print("aviso de prueba:", "enviado" if ok else "NO se pudo enviar")
    # HORA_MINUTOS = cuanto dura la ronda; revisa cada 2 minutos hasta que se acaba.
    # Sin esa variable hace una sola revision.
    fin = time.time() + float(os.environ.get("HORA_MINUTOS", "0") or 0) * 60
    seguidas = 0
    while True:
        try:
            estado, detalle = revisar(cfg)
        except Exception as e:
            estado, detalle = "caida", "error inesperado: " + motivo(e)
        print(time.strftime("%H:%M:%S"), "estado:", estado, "|", detalle if estado == "caida" else "", flush=True)
        if estado == "avisar":
            if seguidas % 3 == 0:  # avisa al cambiar y luego cada ~6 minutos mientras siga asi
                ok = avisar_telefono(cfg, "Puede haber horas para la licencia. Entra YA a la página.")
                print("aviso al telefono:", "enviado" if ok else "NO se pudo enviar", flush=True)
            seguidas += 1
        else:
            seguidas = 0
        if time.time() + 120 > fin:
            return 0
        time.sleep(120)


def main():
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Vigilante de horas para licencia de conducir")
    ap.add_argument("--config", default=os.path.join(AQUI, "config.ini"))
    ap.add_argument("--configurar", action="store_true", help="volver a preguntar los datos")
    ap.add_argument("--una-vez", action="store_true", help="revisa una sola vez y muestra el resultado")
    ap.add_argument("--nube", action="store_true", help="una revision usando variables de entorno (servidor)")
    ap.add_argument("--probar-alarma", action="store_true", help="hace sonar la alarma para probarla")
    a = ap.parse_args()

    if a.nube:
        sys.exit(nube())
    cfg = Config(os.path.abspath(a.config))
    if a.probar_alarma:
        cfg.cargar()
        cfg.url = cfg.url or "about:blank"
        alarma(cfg, "Esto es solo una PRUEBA de la alarma.", max_segundos=60)
        return
    if a.configurar or not cfg.cargar():
        configurar(cfg)
    if a.una_vez:
        estado, detalle = revisar(cfg)
        print(estado, "|", detalle)
        return
    vigilar(cfg)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nDetenido.")
