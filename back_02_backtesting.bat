@echo off
chcp 65001 >nul
title FreqTrade - 回测 BTCFullPosition
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
set "CFG=user_data\btc\config.json"
set "STRATEGY=BTCFullPosition"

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
if not exist "user_data\btc\%STRATEGY%.py" (
    echo [错误] 未找到策略文件: user_data\btc\%STRATEGY%.py
    pause
    exit /b 1
)

if not exist "user_data\strategies" mkdir "user_data\strategies"
copy /Y "user_data\btc\%STRATEGY%.py" "user_data\strategies\%STRATEGY%.py" >nul

echo ========================================
echo 回测: %STRATEGY%
echo 配置: %CFG%
echo ========================================
echo.

"%PY%" -m freqtrade backtesting -c "%CFG%" --strategy "%STRATEGY%" --breakdown day week month --enable-protections --cache none

echo.
echo ========================================
echo 回测完成
echo 结果目录: user_data\backtest_results
echo ========================================
echo.
pause
