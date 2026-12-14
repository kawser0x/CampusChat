@echo off
setlocal
cd /d "%~dp0" || goto missing_files
if not exist "server.py" goto missing_files
if not exist "static\index.html" goto missing_files
if not exist "vendor\segno\__init__.py" goto missing_files

set "CAMPUS_PYTHON=python"
python -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>&1
if not errorlevel 1 goto start
set "CAMPUS_PYTHON=py -3"
py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>&1
if errorlevel 1 goto missing_python

:start
%CAMPUS_PYTHON% -B -u server.py --open
if not errorlevel 1 exit /b 0
echo.
pause
exit /b 1

:missing_files
echo Extract the whole Campus-Chat-TCP.zip first, then double-click this launcher in the extracted folder.
pause
exit /b 1

:missing_python
echo Install Python 3.11 or later, then double-click this launcher again.
pause
exit /b 1
