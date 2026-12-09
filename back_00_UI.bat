@echo off
chcp 65001 >nul
title FreqTrade - 安装/更新内置 UI
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [错误] 未找到虚拟环境: %PY%
    pause
    exit /b 1
)

echo ========================================
echo FreqTrade 内置 UI 安装/更新
echo ========================================
echo.

"%PY%" -m freqtrade install-ui

echo.
echo ========================================
echo UI 处理完成
echo 启动 WebServer 后浏览器访问其地址即可打开 UI
echo 默认 http://127.0.0.1:8080 见 user_data/webserver_config.json
echo ========================================
echo.
pause
