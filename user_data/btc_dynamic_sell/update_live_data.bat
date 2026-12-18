@echo off
chcp 65001 >nul
title FreqTrade - 更新 BtcDynamicSell 数据
cd /d "%~dp0\..\.."

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [错误] 未找到虚拟环境: %PY%
    pause
    exit /b 1
)

echo === 增量更新资金费率 / 恐慌贪婪指数 / 币安永续行情 ===
"%PY%" scripts\btc_dynamic_sell\update_live_data.py
if errorlevel 1 echo [警告] 部分数据更新失败，请检查代理/网络
pause
