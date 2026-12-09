@echo off
chcp 65001 >nul
title FreqTrade - WebServer
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
set "CFG=user_data\webserver_config.json"

if not exist "%PY%" (
    echo [错误] 未找到虚拟环境: %PY%
    pause
    exit /b 1
)
if not exist "%CFG%" (
    echo [错误] 未找到配置文件: %CFG%
    pause
    exit /b 1
)

REM 统一回测结果目录，便于 UI 集中显示
set "FREQTRADE__ui__backtest_results_dir=user_data/backtest_results"

echo ========================================
echo 启动 WebServer
echo 配置: %CFG%
echo 地址: http://127.0.0.1:8080
echo ========================================
echo.

"%PY%" -m freqtrade webserver -c "%CFG%"

pause
