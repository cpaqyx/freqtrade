@echo off
chcp 65001 >nul
title FreqTrade - BtcDynamicSell 实盘
cd /d "%~dp0\..\.."

set "PY=.venv\Scripts\python.exe"
set "CFG=user_data\config_btc_dynamic_1d_live.json"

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
if not exist "user_data\models\btc_dynamic_sell_btc\registry.json" (
    echo [错误] 未找到模型 registry.json
    pause
    exit /b 1
)

echo ========================================
echo 启动 BtcDynamicSell 实盘
echo 配置: %CFG%
echo 说明: 策略内部已开启辅助数据自动刷新（启动同步 + 每15分钟检查，数据到期才请求）
echo       API: http://127.0.0.1:8086
echo ========================================
echo.

"%PY%" scripts\btc_dynamic_sell\update_live_data.py --skip-download
if errorlevel 1 echo [警告] 启动前辅助数据刷新失败，策略启动后会继续自动重试，请检查代理/网络

"%PY%" -m freqtrade trade --config "%CFG%" --strategy BtcDynamicSell
pause
