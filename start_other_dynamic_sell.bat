@echo off
chcp 65001 >nul
rem 本机快捷入口：双击进入 OtherDynamicSell 多币种启动菜单（可选实盘/模拟盘/更新数据，并选择币种）
cd /d "%~dp0"
call "user_data\other_dynamic_sell\menu.bat" %*
exit /b %ERRORLEVEL%
