@echo off
chcp 65001 >nul
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
set QT_QPA_PLATFORM=offscreen
echo 正在运行 PMWorkbench 图形界面回归（不会打开窗口，不会动你的数据）……
if exist "%~dp0..\_env\Scripts\python.exe" (
    "%~dp0..\_env\Scripts\python.exe" -m unittest discover -s tests -v
) else (
    python -m unittest discover -s tests -v
)
set CODE=%ERRORLEVEL%
echo.
if "%CODE%"=="0" (echo 全部通过。) else (echo 有失败用例，请把上面的输出和 tests\_artifacts 一起发给维护人员。)
pause
exit /b %CODE%
