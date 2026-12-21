@echo off
chcp 65001 >nul
title FreqTrade - BitgetDynamicSell 实盘
cd /d "%~dp0\..\.."

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [错误] 未找到虚拟环境: %PY%
    pause
    exit /b 1
)

rem 用法: start_live.bat [btc|eth|sol|all ...]；不带参数则弹出币种菜单（只启动所选币种）
"%PY%" scripts\bitget_dynamic_sell\launcher.py live %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
