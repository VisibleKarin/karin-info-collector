@echo off
setlocal
set "NOTICE_PY="
rem Prefer the default registered Python (dev machine 3.14; verified on 3.13).
py.exe -c "import sys; sys.exit(sys.version_info < (3,11,5))" >nul 2>nul
if not errorlevel 1 goto python_launcher
for /f "delims=" %%P in ('where.exe python.exe 2^>nul ^| findstr.exe /I /V /L /C:"Microsoft\WindowsApps"') do (
    if not defined NOTICE_PY (
        "%%P" -c "import sys; sys.exit(sys.version_info < (3,11,5))" >nul 2>nul
        if not errorlevel 1 set "NOTICE_PY=%%P"
    )
)
if defined NOTICE_PY goto start
for %%P in ("%USERPROFILE%\miniconda3\python.exe" "%USERPROFILE%\anaconda3\python.exe" "%LOCALAPPDATA%\Programs\Python\Python3*\python.exe") do (
    if not defined NOTICE_PY if exist "%%~P" (
        "%%~P" -c "import sys; sys.exit(sys.version_info < (3,11,5))" >nul 2>nul
        if not errorlevel 1 set "NOTICE_PY=%%~P"
    )
)
if defined NOTICE_PY goto start
for /d %%R in ("%ProgramFiles%\WindowsApps\OpenAI.CodexPrimaryRuntime.*") do (
    if not defined NOTICE_PY if exist "%%~R\dependencies\python\python.exe" (
        "%%~R\dependencies\python\python.exe" -c "import sys; sys.exit(sys.version_info < (3,11,5))" >nul 2>nul
        if not errorlevel 1 set "NOTICE_PY=%%~R\dependencies\python\python.exe"
    )
)
if defined NOTICE_PY goto start
echo Python 3.11.5+ was not found on this computer.
echo Install it from https://www.python.org/downloads/ and tick "Add Python to PATH", then double-click this file again.
exit /b 1
:start
"%NOTICE_PY%" "%~dp0launcher.py" %*
exit /b %errorlevel%
:python_launcher
py.exe "%~dp0launcher.py" %*
exit /b %errorlevel%
