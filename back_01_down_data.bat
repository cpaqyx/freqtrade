@echo off
chcp 65001 >nul
title FreqTrade - 下载K线数据(全量现货)
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
set "CFG=user_data\common\spot.json"
set "TFS=1d 1h 5m 1m"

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

rem 币对@起点日期(币安现货真实上线日,早于该日无数据)
set "PAIRS=ETH/USDT@20170817 BTC/USDT@20170817 ADA/USDT@20180417 XRP/USDT@20180504 TRX/USDT@20180611 DOGE/USDT@20190705 SOL/USDT@20200811 SUI/USDT@20230503 ENA/USDT@20240402"

echo ========================================
echo 下载K线数据 - 现货 spot.json
echo 周期: %TFS%
echo 范围: 各币从币安现货真实上线日起的全量历史
echo 交易对: 9 个
echo 说明: 已存在的数据会向前补齐(--prepend),不删除旧数据
echo       1m 全量数据量最大,耗时最长,请耐心等待
echo ========================================
echo.

for %%A in (%PAIRS%) do (
    for /f "tokens=1,2 delims=@" %%P in ("%%A") do (
        echo.
        echo ---------- 下载 %%P  起点 %%Q ----------
        "%PY%" -m freqtrade download-data -c "%CFG%" --pairs %%P --timeframes %TFS% --trading-mode spot --data-format-ohlcv feather --timerange %%Q- --prepend
        echo ---------- %%P 结束 (exit=%ERRORLEVEL%) ----------
    )
)

echo.
echo ========================================
echo 全部下载完成
echo 数据目录: user_data\data\binance
echo ========================================
echo.
pause
