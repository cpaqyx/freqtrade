@echo off
chcp 65001 >nul
title FreqTrade - BitgetDynamicSell 模拟盘 dry-run
cd /d "%~dp0\..\.."

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [错误] 未找到虚拟环境: %PY%
    pause
    exit /b 1
)

rem 用法: start_dryrun.bat [btc|eth|sol|all ...]；不带参数则弹出币种菜单
rem dry-run 使用独立数据库 tradesv3_bitget_dynamic_<coin>_dryrun.sqlite 与 live_state_dryrun.json
"%PY%" scripts\bitget_dynamic_sell\launcher.py dryrun %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
