@echo off
chcp 65001 >nul
cd /d "%~dp0\..\.."
echo === qlib 对齐回测（annual 方案，合成同源数据）===
.venv\Scripts\python.exe -m freqtrade backtesting --config user_data\config_btc_dynamic_1d_qlib_alignment.json --strategy BtcDynamicSell --datadir user_data\data_qlib_alignment\binance --timerange 20210101-20261210 --cache none --export trades
.venv\Scripts\python.exe scripts\btc_dynamic_sell\compare_qlib.py --scheme annual
pause
