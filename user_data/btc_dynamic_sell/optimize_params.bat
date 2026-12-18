@echo off
chcp 65001 >nul
cd /d "%~dp0\..\.."
echo === 自动参数优化（hyperopt 训练 + 样本外验证）===
.venv\Scripts\python.exe scripts\btc_dynamic_sell\optimize_params.py %*
pause
