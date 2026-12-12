@echo off
rem Starts Chess Analyser on Windows. The first run also downloads the Python packages it needs.
rem They are kept outside this folder, so replacing the folder (an update) doesn't download them again.
setlocal
title Chess Analyser
cd /d "%~dp0"
set "VENV=%USERPROFILE%\.local\share\chess-analyser\venv"
set "PY=%VENV%\Scripts\python.exe"

if not exist "chessanalyser\__main__.py" goto notunzipped

"%PY%" -c "" >nul 2>nul && goto packages

rem --- find Python 3.10 or newer, create the environment
set "SYSPY="
set "CHECK=import sys; sys.exit(sys.version_info < (3, 10))"
py -3 -c "%CHECK%" >nul 2>nul && set "SYSPY=py -3"
if not defined SYSPY python -c "%CHECK%" >nul 2>nul && set "SYSPY=python"
if not defined SYSPY goto nopython
echo Preparing Chess Analyser...
%SYSPY% -m venv --clear "%VENV%" || goto failed

:packages
rem requirements.txt is copied after a successful install: if it's the same, nothing to do
fc /b requirements.txt "%VENV%\requirements.txt" >nul 2>nul && goto run
echo Downloading what the app needs. This takes a few minutes, only this time...
"%PY%" -m pip install --disable-pip-version-check -r requirements.txt || goto failed
copy /y requirements.txt "%VENV%\requirements.txt" >nul

:run
start "" "%VENV%\Scripts\pythonw.exe" -m chessanalyser
exit /b 0

:notunzipped
echo Please unzip the whole folder first (right-click the ZIP, "Extract all"), then run start.bat from there.
pause
exit /b 1

:nopython
echo Python 3.10 or newer was not found.
echo Install it from https://www.python.org/downloads/ and run start.bat again.
echo If the installer offers "Add Python to PATH", tick it.
pause
exit /b 1

:failed
echo.
echo Something went wrong, see the messages above. Check your internet connection and run start.bat again.
pause
exit /b 1
