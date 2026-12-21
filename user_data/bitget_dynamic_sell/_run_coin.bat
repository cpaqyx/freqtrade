@echo off
chcp 65001 >nul
setlocal EnableExtensions
rem BitgetDynamicSell 单币种运行器（由 launcher.py / *.bat 调用，请不要直接双击）
rem 用法: _run_coin.bat ^<live^|dryrun^> ^<coin^>

set "MODE=%~1"
set "COIN=%~2"
if "%MODE%"=="" goto :usage
if "%COIN%"=="" goto :usage
if /i not "%MODE%"=="live" if /i not "%MODE%"=="dryrun" goto :usage

cd /d "%~dp0\..\.."
set "ROOT=%CD%"
set "PY=%ROOT%\.venv\Scripts\python.exe"
set "SYS_DIR=%ROOT%\user_data\bitget_dynamic_sell"
set "CFG=%SYS_DIR%\config_bitget_dynamic_1d_%COIN%_live.json"
set "UPDATER=%ROOT%\scripts\bitget_dynamic_sell\update_live_data.py"

if /i "%COIN%"=="btc" (
    set "MODEL=%ROOT%\user_data\models\btc_dynamic_sell_btc\registry.json"
) else (
    set "MODEL=%ROOT%\user_data\models\other_dynamic_sell_%COIN%\registry.json"
)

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
if not exist "%MODEL%" (
    echo [错误] 未找到模型 registry: %MODEL%
    pause
    exit /b 1
)

if /i "%MODE%"=="dryrun" (
    set "MODE_LABEL=模拟盘 dry-run"
) else (
    set "MODE_LABEL=实盘"
)
title FreqTrade - BitgetDynamicSell %MODE_LABEL% [%COIN%]

echo ========================================
echo BitgetDynamicSell %MODE_LABEL% - %COIN%  (Bitget USDT 永续 逐仓 isolated / UTC 00:00 日界(北京 08:00))
echo 配置: %CFG%
echo 辅助数据: 启动前同步刷新一次（失败不阻塞，策略进程内每15分钟检查、到期才请求）
if /i "%MODE%"=="dryrun" echo 数据库: tradesv3_bitget_dynamic_%COIN%_dryrun.sqlite（--dry-run 不会下真实订单）
echo ========================================
echo.

echo [1/2] 同步辅助数据（Bitget 资金费 / 恐慌贪婪）...
"%PY%" "%UPDATER%" --config "%CFG%" --force
if errorlevel 1 echo [警告] 启动前辅助数据刷新失败，策略启动后会继续自动重试，请检查代理/网络

echo [2/2] 启动 freqtrade（%MODE_LABEL%）...
if /i "%MODE%"=="dryrun" (
    "%PY%" -m freqtrade trade --config "%CFG%" --strategy BitgetDynamicSell --strategy-path "%SYS_DIR%" --dry-run --db-url "sqlite:///tradesv3_bitget_dynamic_%COIN%_dryrun.sqlite"
) else (
    "%PY%" -m freqtrade trade --config "%CFG%" --strategy BitgetDynamicSell --strategy-path "%SYS_DIR%"
)
set "RC=%ERRORLEVEL%"
echo.
echo BitgetDynamicSell %COIN% 已退出（退出码 %RC%）
pause
exit /b %RC%

:usage
echo 用法: _run_coin.bat ^<live^|dryrun^> ^<coin^>
pause
exit /b 2
