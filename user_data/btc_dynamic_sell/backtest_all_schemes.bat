@echo off
chcp 65001 >nul
cd /d "%~dp0\..\.."
echo === 全部 8 个滚动方案对齐回测 + 逐笔对比 ===
.venv\Scripts\python.exe scripts\btc_dynamic_sell\run_all_schemes.py
.venv\Scripts\python.exe scripts\btc_dynamic_sell\verify_alignment_gate.py
pause
