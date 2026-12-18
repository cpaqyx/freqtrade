@echo off
chcp 65001 >nul
cd /d "%~dp0\..\.."
echo === 真实币安永续数据回测（先运行 update_live_data.bat 更新数据）===
.venv\Scripts\python.exe -m freqtrade backtesting --config user_data\config_btc_dynamic_1d_backtest_real.json --strategy BtcDynamicSell --datadir user_data\data\binance --timerange 20210101-20261218 --cache none --export trades
.venv\Scripts\python.exe scripts\btc_dynamic_sell\compare_qlib.py --scheme annual --out user_data\btc_dynamic_sell\realdata
pause
