@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   Jetson 多型号产测上位机 - Windows 端一键构建单文件 DEB
echo ============================================================
python build_deb_on_windows.py %*
if errorlevel 1 (
    echo.
    echo [错误] 构建失败，请检查是否已安装 Python 3。
) else (
    echo.
    echo [完成] 已在 dist\ 目录生成单文件离线 .deb 安装包！
    explorer dist
)
pause
