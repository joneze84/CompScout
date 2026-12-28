@echo off
setlocal EnableExtensions
title CompScout
pushd "%~dp0"
if not exist app.py goto not_unzipped

rem Sets CompScout up, puts its icon on the desktop, then opens it. After that, the icon is all you need.
rem Your data, the app's own Python packages and its background browser live outside this folder, so a cloud backup such as OneDrive never touches them.
rem The folder is chosen on the app's Settings page and kept in data_folder.txt.
chcp 65001 >nul
set "FOLDER="
if exist data_folder.txt set /p FOLDER=<data_folder.txt
if defined FOLDER call :drive_only
if defined COMPSCOUT_HOME (
    set "COMPSCOUT_FIXED=1"
) else (
    if defined FOLDER (set "COMPSCOUT_HOME=%FOLDER%") else (set "COMPSCOUT_HOME=%USERPROFILE%\.compscout")
)
set "PLAYWRIGHT_BROWSERS_PATH=%COMPSCOUT_HOME%\browsers"
set "VENV=%COMPSCOUT_HOME%\venv"
set "VPY=%VENV%\Scripts\python.exe"
set "PYTHONUTF8=1"
if not exist "%COMPSCOUT_HOME%\" mkdir "%COMPSCOUT_HOME%"
if not exist "%COMPSCOUT_HOME%\" goto no_folder

if exist "%VPY%" (
    "%VPY%" -c "import sys" >nul 2>&1
    if not errorlevel 1 goto packages
    echo The app's Python setup is damaged, so it will be rebuilt.
    rmdir /s /q "%VENV%"
)

call :find_python
if defined PY goto make_venv

echo.
echo CompScout needs Python 3.10 or newer, which was not found on this computer.
where winget >nul 2>&1
if errorlevel 1 goto python_by_hand
choice /c YN /m "Install Python 3.12 from Microsoft's winget store now"
if errorlevel 2 goto python_by_hand
winget install --id Python.Python.3.12 -e --source winget --scope user
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    set PY="%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    goto make_venv
)
call :find_python
if defined PY goto make_venv

:python_by_hand
echo.
echo Install Python from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
echo Then double-click this file again.
goto failed

:make_venv
echo Setting up CompScout. This happens once and takes a few minutes.
%PY% -m venv "%VENV%"
if errorlevel 1 goto failed

:packages
fc /b requirements.txt "%VENV%\installed.txt" >nul 2>&1
if not errorlevel 1 if exist "%PLAYWRIGHT_BROWSERS_PATH%\" goto start
echo Installing packages...
"%VPY%" -m pip install --disable-pip-version-check --no-cache-dir --quiet --upgrade -r requirements.txt
if errorlevel 1 goto failed
echo Installing the background browser...
"%VPY%" -m playwright install chromium
if errorlevel 1 goto failed
copy /y requirements.txt "%VENV%\installed.txt" >nul

:start
"%VPY%" database.py
if errorlevel 1 goto failed
"%VPY%" launch.py --shortcut
if not exist "%VENV%\Scripts\pythonw.exe" goto failed
start "" "%VENV%\Scripts\pythonw.exe" launch.py --ready
echo.
echo CompScout is opening. This window closes by itself.
echo From now on, use the CompScout icon on your desktop.
ping -n 5 127.0.0.1 >nul
goto done

:find_python
set "PY="
for %%P in ("py -3" "python" "python3") do (
    if not defined PY (
        %%~P -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
        if not errorlevel 1 set "PY=%%~P"
    )
)
exit /b 0

:drive_only
rem Ignores a saved folder that does not start with a drive letter. Kept apart because Windows cannot cut up an empty value.
if not "%FOLDER:~1,1%"==":" set "FOLDER="
exit /b 0

:not_unzipped
echo.
echo CompScout is still inside its zip file, so it can't start yet.
echo Right-click the zip, choose "Extract All", then open the new folder and double-click start_app there.
pause
popd
exit /b 1

:no_folder
echo.
echo The data folder %COMPSCOUT_HOME% could not be opened.
echo If it is on a drive that is unplugged, connect the drive and try again.
echo To go back to the standard folder, delete data_folder.txt from this folder.
pause
popd
exit /b 1

:failed
echo.
echo CompScout could not start. The messages above say why.
echo Check your internet connection, then double-click this file to try again.
pause
popd
exit /b 1

:done
popd
exit /b 0
