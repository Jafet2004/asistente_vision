@echo off
rem Genera dist\Vision.exe (sin ventana de consola). Ejecutar con el entorno virtual activado.
cd /d "%~dp0"
python -m pip install -r requirements-voice.txt pyinstaller || goto :error
python -m PyInstaller --noconfirm --clean --noconsole --onefile --name Vision ^
  --collect-all vosk --collect-all sounddevice --collect-all _sounddevice_data ^
  --hidden-import pyttsx3.drivers --hidden-import pyttsx3.drivers.sapi5 ^
  --hidden-import comtypes --hidden-import pystray._win32 ^
  vision.py || goto :error
echo.
echo Listo: dist\Vision.exe
echo Copia junto al .exe: .env, config.json y la carpeta model-es.
echo Para que arranque solo:  python install_autostart.py --exe dist\Vision.exe
pause
exit /b 0
:error
echo Fallo la compilacion. Revisa los mensajes anteriores.
pause
exit /b 1
