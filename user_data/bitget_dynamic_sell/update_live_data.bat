@echo off
chcp 65001 >nul
title FreqTrade - BitgetDynamicSell 更新辅助数据
cd /d "%~dp0\..\.."

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [错误] 未找到虚拟环境: %PY%
    pause
    exit /b 1
)

rem 用法: update_live_data.bat [--full] [btc|eth|sol|all ...]；不带币种则弹出币种菜单
"%PY%" scripts\bitget_dynamic_sell\launcher.py update %*
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%
