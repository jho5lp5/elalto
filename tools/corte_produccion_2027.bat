@echo off
setlocal
cd /d "%~dp0.."
if not exist logs mkdir logs
if not exist backups mkdir backups

set "PYTHON_EXE=C:\Users\jholp\AppData\Local\Programs\Python\Python39\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

echo ===== Corte produccion 2027 %DATE% %TIME% =====>> logs\corte_produccion_2027.log
"%PYTHON_EXE%" manage.py corte_produccion_2027 --confirmar --activar-produccion >> logs\corte_produccion_2027.log 2>&1
set "EXITCODE=%ERRORLEVEL%"
echo ===== Fin corte codigo %EXITCODE% =====>> logs\corte_produccion_2027.log
exit /b %EXITCODE%
