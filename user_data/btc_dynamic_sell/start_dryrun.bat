@echo off
chcp 65001 >nul
title FreqTrade - BtcDynamicSell dry-run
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

echo === 启动 dry-run 模拟盘（--dry-run 强制模拟，配置中 dry_run=false 也不会下真实订单）===
"%PY%" scripts\btc_dynamic_sell\update_live_data.py --skip-download
if errorlevel 1 echo [警告] 辅助数据刷新失败，策略启动后会继续自动重试
"%PY%" -m freqtrade trade --config "%CFG%" --strategy BtcDynamicSell --dry-run
pause
