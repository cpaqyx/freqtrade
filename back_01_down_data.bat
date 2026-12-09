@echo off
chcp 65001 >nul
title FreqTrade - 下载K线数据(全量)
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
echo 周期: 1d 1h 5m 1m
echo 范围: 交易所全部可用历史(尽可能多)
echo 交易对: 9 个
echo 说明: 全量历史数据量大、耗时较长,请耐心等待
echo ========================================
echo.

"%PY%" -m freqtrade download-data -c "%CFG%" --timeframes 1d 1h 5m 1m --trading-mode spot --data-format-ohlcv feather --days 10000 --prepend

echo.
echo ========================================
echo 数据下载完成
echo 数据目录: user_data\data\binance
echo ========================================
echo.
pause
