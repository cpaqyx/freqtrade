@echo off
chcp 65001 >nul
title FreqTrade - 下载K线数据
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
set "CFG=user_data\common\spot.json"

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

echo ========================================
echo 下载K线数据 - 现货 spot.json
echo 周期: 5m 1h   天数: 90
echo ========================================
echo.

"%PY%" -m freqtrade download-data -c "%CFG%" --days 90 --timeframes 5m 1h --trading-mode spot

echo.
echo ========================================
echo 数据下载完成
echo 数据目录: user_data\data
echo ========================================
echo.
pause
