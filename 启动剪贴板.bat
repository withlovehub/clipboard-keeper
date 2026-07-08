@echo off
chcp 65001 >nul
cd /d "%~dp0"

:: ═══════════════════════════════════════════════════════
:: 剪贴板管家 — Windows 一键启动脚本
:: 用 pythonw 后台启动，不弹命令行黑窗
:: ═══════════════════════════════════════════════════════

:: 优先查找 pythonw.exe（静默启动，无控制台窗口）
:: 查找顺序：当前目录 venv → PATH 中的 pythonw → 回退到 python

set PYTHON=

:: 1. 检查项目目录下的 venv
if exist "%~dp0venv\Scripts\pythonw.exe" (
    set "PYTHON=%~dp0venv\Scripts\pythonw.exe"
    goto :found
)
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    set "PYTHON=%~dp0.venv\Scripts\pythonw.exe"
    goto :found
)

:: 2. 从 PATH 查找 pythonw.exe
for %%i in (pythonw.exe) do (
    set "PYTHON=%%~$PATH:i"
)
if not "%PYTHON%"=="" goto :found

:: 3. 回退到 python.exe（会显示控制台窗口，但至少能跑）
for %%i in (python.exe) do (
    set "PYTHON=%%~$PATH:i"
)
if not "%PYTHON%"=="" goto :found

:: 4. 试试 py launcher
where py >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    set "PYTHON=py"
    goto :found
)

echo [❌] 找不到 Python！请先安装 Python 3.9+
echo [💡] 下载地址：https://www.python.org/downloads/
pause
exit /b 1

:found
echo [🚀] 启动剪贴板管家...
start "" "%PYTHON%" "%~dp0clipboard_app.py"
exit
