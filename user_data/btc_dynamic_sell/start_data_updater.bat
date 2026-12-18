@echo off
chcp 65001 >nul
title FreqTrade - 辅助数据常驻刷新
cd /d "%~dp0\..\.."

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [错误] 未找到虚拟环境: %PY%
    pause
    exit /b 1
)

echo === 独立运行辅助数据定时刷新（资金费/恐慌贪婪，每15分钟 + 每天UTC0后一次）===
echo 说明: 实盘进程内部已自带同样的刷新线程，本脚本仅用于需要独立定时更新的场景
"%PY%" scripts\btc_dynamic_sell\live_data_daemon.py --config user_data\config_btc_dynamic_1d_live.json --interval 900
pause
