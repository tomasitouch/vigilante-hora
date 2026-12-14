@echo off
chcp 65001 >nul
title Prueba de alarma
cd /d "%~dp0"
python vigilar.py --probar-alarma
echo.
pause
