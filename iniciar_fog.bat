@echo off
rem Inicia el nodo fog local; la primera vez crea fog_local\venv e instala las dependencias
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
if not exist fog_local\venv\Scripts\python.exe (
  echo Creando el entorno de Python en fog_local\venv ^(solo la primera vez^)...
  py -3.12 -m venv fog_local\venv || python -m venv fog_local\venv || goto :sinpython
  fog_local\venv\Scripts\python.exe -m pip install --disable-pip-version-check -q -r fog_local\requirements.txt || goto :sinpip
)
fog_local\venv\Scripts\python.exe fog_local\iniciar.py %*
goto :eof

:sinpython
echo No se encontro Python 3.12. Instalalo desde python.org y vuelve a intentarlo.
pause
goto :eof

:sinpip
echo Fallo la instalacion de dependencias. Revisa la conexion a internet y vuelve a intentarlo.
rmdir /s /q fog_local\venv
pause
