@echo off
rem Baut dist\GrabKeep.exe (eine einzelne Datei, ohne Konsole).
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" py -3 -m venv .venv
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -U -r requirements.txt pyinstaller
if errorlevel 1 exit /b 1

".venv\Scripts\python.exe" -c "import app; app.make_icon(256).save('build-icon.ico', sizes=[(16,16),(32,32),(48,48),(256,256)])"
if errorlevel 1 exit /b 1

".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name GrabKeep --icon build-icon.ico ^
    --add-data "static;static" ^
    --collect-all yt_dlp_ejs ^
    --hidden-import pystray._win32 ^
    --exclude-module imageio_ffmpeg --exclude-module deno ^
    app.py
if errorlevel 1 exit /b 1

del build-icon.ico
echo.
echo Fertig: dist\GrabKeep.exe
