@echo off
chcp 65001 >nul
title Alerta hora licencia - NO CERRAR
cd /d "%~dp0"
python vigilar.py
echo.
pause
