@echo off
chcp 65001 >nul
title FreqTrade - HtxDynamicSell 菜单
cd /d "%~dp0\..\.."
set "PY=.venv\Scripts\python.exe"
"%PY%" scripts\htx_dynamic_sell\launcher.py menu
pause
