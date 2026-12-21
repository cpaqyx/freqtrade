@echo off
chcp 65001 >nul
title FreqTrade - BitgetDynamicSell 菜单
cd /d "%~dp0\..\.."
set "PY=.venv\Scripts\python.exe"
"%PY%" scripts\bitget_dynamic_sell\launcher.py menu
pause
