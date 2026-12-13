@echo off
>nul chcp 65001 2>nul
setlocal
cd /d "%~dp0"
title PMWorkbench 项目模块
set "ENVDIR=%~dp0_env"
set "PYENV=%ENVDIR%\Scripts\python.exe"
set "STAMP=%ENVDIR%\req.stamp"
set "REQ=%~dp0requirements.txt"
set "MIRROR=-i https://pypi.tuna.tsinghua.edu.cn/simple --timeout 20 --retries 2"
set "MIRROR2=-i https://mirrors.aliyun.com/pypi/simple --timeout 20 --retries 2"
set "PY="

rem 查找 Python 3.10 及以上版本：先找 py 启动器，再找 PATH 里的 python
if exist "%PYENV%" set "PY=ready"
if not defined PY (
    py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY=py -3"
)
if not defined PY (
    python -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY=python"
)
if not defined PY (
    echo 未检测到 Python 3.10 或更高版本。
    echo 请先安装 Python 3.12，安装时勾选 Add python.exe to PATH，然后重新运行本文件。
    pause
    exit /b 1
)

rem 首次运行：在本目录下建立独立运行环境，不影响电脑上其他 Python 程序
if not exist "%PYENV%" (
    echo 首次运行：正在准备运行环境，需要几分钟，请勿关闭本窗口……
    %PY% -m venv "%ENVDIR%"
    if errorlevel 1 goto fail
    if not exist "%PYENV%" goto fail
    "%PYENV%" -m pip install -q %MIRROR% --upgrade pip
    "%PYENV%" -m pip install %MIRROR% -r "%REQ%"
    if errorlevel 1 (
        echo 主镜像安装失败，改用备用镜像重试……
        "%PYENV%" -m pip install %MIRROR2% -r "%REQ%"
    )
    if errorlevel 1 goto fail
    "%PYENV%" "%~dp0check_env.py" "%REQ%" "%STAMP%" --done
    if errorlevel 1 goto fail
)

rem 依赖清单与运行环境不一致时（例如手动覆盖更新过软件）自动补装
if not exist "%PYENV%" goto fail
"%PYENV%" "%~dp0check_env.py" "%REQ%" "%STAMP%"
if errorlevel 1 (
    echo 软件依赖有更新，正在补充安装，请稍候……
    "%PYENV%" -m pip install %MIRROR% -r "%REQ%"
    if errorlevel 1 (
        echo 主镜像安装失败，改用备用镜像重试……
        "%PYENV%" -m pip install %MIRROR2% -r "%REQ%"
    )
    if errorlevel 1 goto fail
    "%PYENV%" "%~dp0check_env.py" "%REQ%" "%STAMP%" --done
)

start "" "%ENVDIR%\Scripts\pythonw.exe" "%~dp0main.py"
exit /b 0

:fail
echo.
echo 运行环境准备失败。请检查网络连接后重新运行本文件。
echo 如果下载很慢或一直不动，可以手动执行下面这条命令（会显示进度）：
echo   _env\Scripts\python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
pause
exit /b 1
