@echo off
>nul chcp 65001 2>nul
setlocal
cd /d "%~dp0"
title PMWorkbench 项目模块
set "ENVDIR=%~dp0_env"
set "PYENV=%ENVDIR%\Scripts\python.exe"
set "PYW=%ENVDIR%\Scripts\pythonw.exe"
set "STAMP=%ENVDIR%\req.stamp"
set "REQ=%~dp0requirements.txt"
set "MIRROR=-i https://pypi.tuna.tsinghua.edu.cn/simple --timeout 20 --retries 2"
set "MIRROR2=-i https://mirrors.aliyun.com/pypi/simple --timeout 20 --retries 2"
rem 锁定依赖只验证过 Python 3.11-3.13：太旧装不上，太新可能没有对应版本的包
set "VERCHECK=import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] <= (3,13) else 1)"
set "PY="

rem 更新脚本留下的新版 Update.bat 在这里换上（更新时它正被占用，不能直接覆盖）
if exist "%~dp0Update.bat.new" move /y "%~dp0Update.bat.new" "%~dp0Update.bat" >nul 2>nul

if not exist "%~dp0main.py" goto incomplete
if not exist "%REQ%" goto incomplete
if not exist "%~dp0check_env.py" goto incomplete

rem 已有运行环境：先确认里面的 Python 版本在支持范围内且能运行
if exist "%PYENV%" (
    "%PYENV%" -c "%VERCHECK%" >nul 2>nul
    if errorlevel 1 goto badenv
    goto checkdeps
)

rem 查找 Python 3.11-3.13：先按版本找 py 启动器，再找 PATH 里的 python
for %%V in (3.13 3.12 3.11) do if not defined PY call :trypy %%V
if not defined PY (
    python -c "%VERCHECK%" >nul 2>nul
    if not errorlevel 1 set "PY=python"
)
if not defined PY goto nopython

rem 首次运行：在本目录下建立独立运行环境，不影响电脑上其他 Python 程序
echo 首次运行：正在准备运行环境，需要几分钟，请勿关闭本窗口……
%PY% -m venv "%ENVDIR%"
if errorlevel 1 goto fail
if not exist "%PYENV%" goto fail
"%PYENV%" -m pip install -q %MIRROR% --upgrade pip
if errorlevel 1 echo 提醒：pip 升级没成功，继续用现有 pip 安装依赖。

:checkdeps
rem 依赖清单与运行环境不一致时（例如手动覆盖更新过软件）自动补装
if not exist "%PYENV%" goto fail
"%PYENV%" "%~dp0check_env.py" "%REQ%" "%STAMP%"
if errorlevel 1 (
    echo 软件依赖有更新，正在补充安装，请稍候……
    call :installdeps
    if errorlevel 1 goto fail
    call :writestamp
)

rem 探活：清单指纹对得上不等于包没坏（杀毒软件可能删掉包里的文件）。
rem 带缓存探活：环境签名没变且上次探活成功在 7 天内时跳过逐个 import（省约 1 秒）；
rem 签名变化/缓存过期才真 import，失败不写缓存。关键包 import 不了就强制重装
rem 一遍（重装会改变环境签名，下面的复探必然是完整探活）；还不行给出删 _env 的兜底。
set "PROBE_TRIED="
:probe
"%PYENV%" "%~dp0check_env.py" --probe-cached "%REQ%" "%ENVDIR%\probe.cache"
if not errorlevel 1 goto launch
if defined PROBE_TRIED goto failprobe
set "PROBE_TRIED=1"
echo 检测到依赖包缺失或损坏，正在重新安装，请稍候……
call :installdeps --force-reinstall
if errorlevel 1 goto fail
call :writestamp
goto probe

:launch
if not exist "%PYW%" goto failprobe
start "" "%PYW%" "%~dp0main.py"
exit /b 0

:nopython
echo 未检测到 Python 3.11-3.13（64 位）。
echo 本软件需要预先安装 Python，Start.bat 只会自动准备依赖包，不会安装 Python 本体。
echo 请安装 Python 3.12（64 位），安装时勾选 Add python.exe to PATH，然后重新运行本文件。
echo 如果装的是 3.14 或更高版本，锁定的依赖可能没有对应版本，请改装 3.12。
pause
exit /b 1

:badenv
echo 现有运行环境 _env 里的 Python 版本不在 3.11-3.13 范围内，或运行环境已损坏。
echo 请先确认已安装 Python 3.12（64 位），然后删除本目录下的 _env 文件夹，再重新运行本文件。
echo 数据保存在你首启时选择的数据目录里，不在 _env 里，删除 _env 不影响数据。
pause
exit /b 1

:incomplete
echo 软件文件不完整（缺少 main.py、requirements.txt 或 check_env.py）。
echo 请重新解压完整的安装包，不要只覆盖其中一部分文件；数据目录不要动。
pause
exit /b 1

:failprobe
echo.
echo 依赖包重装后仍无法使用，运行环境可能已损坏，或被杀毒软件拦截。
echo 请删除本目录下的 _env 文件夹后重新运行本文件（会自动重建，不影响数据目录），
echo 并确认杀毒软件没有隔离本目录里的文件。
pause
exit /b 1

:fail
echo.
echo 运行环境准备失败。请检查网络连接后重新运行本文件。
echo 如果下载很慢或一直不动，可以手动执行下面这条命令（会显示进度）：
echo   _env\Scripts\python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
echo 如果反复失败，删除本目录下的 _env 文件夹再重新运行（不影响数据目录）。
pause
exit /b 1

rem ---- 子程序 ----
:trypy
py -%1 -c "%VERCHECK%" >nul 2>nul
if not errorlevel 1 set "PY=py -%1"
goto :eof

:installdeps
rem %~1 可传 --force-reinstall；主镜像失败自动换备用镜像
"%PYENV%" -m pip install %MIRROR% %~1 -r "%REQ%"
if not errorlevel 1 exit /b 0
echo 主镜像安装失败，改用备用镜像重试……
"%PYENV%" -m pip install %MIRROR2% %~1 -r "%REQ%"
exit /b %errorlevel%

:writestamp
"%PYENV%" "%~dp0check_env.py" "%REQ%" "%STAMP%" --done
if errorlevel 1 echo 提醒：依赖记录没写上，下次启动时会再检查一遍依赖。
goto :eof
