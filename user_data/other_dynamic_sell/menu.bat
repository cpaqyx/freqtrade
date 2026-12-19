@echo off
chcp 65001 >nul
title FreqTrade - OtherDynamicSell 启动菜单
cd /d "%~dp0\..\.."

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [错误] 未找到虚拟环境: %PY%
    pause
    exit /b 1
)

rem 菜单：先选操作（实盘 / 模拟盘 / 更新数据），再选币种；只启动所选币种
"%PY%" scripts\other_dynamic_sell\launcher.py menu %*
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%
