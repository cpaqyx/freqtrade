@echo off
chcp 65001 >nul
echo 正在启动 FreqTrade WebServer（内置 UI）...
echo.

REM 获取当前批处理文件所在目录
set "SCRIPT_DIR=%~dp0"

start "FreqTrade WebServer - 后端+UI" cmd /k "cd /d "%SCRIPT_DIR%" && call back_03_show_webserver.bat"

echo.
echo 已启动 WebServer 窗口，内置 UI 随后端一同提供。
echo 启动后浏览器访问: http://127.0.0.1:8080
echo （若页面未更新，可先运行 back_00_UI.bat 安装/更新 UI）
echo.
echo 主窗口即将自动关闭...
timeout /t 2 /nobreak >nul
