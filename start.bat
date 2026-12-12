@echo off
rem GrabKeep starten: richtet beim ersten Mal alles ein, haelt yt-dlp aktuell
rem und oeffnet die Oberflaeche im Browser.
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Erste Einrichtung, das dauert einen Moment ...
    py -3 -m venv .venv 2>nul || python -m venv .venv
    if not exist ".venv\Scripts\python.exe" (
        echo.
        echo Python wurde nicht gefunden. Bitte von https://www.python.org installieren
        echo und dabei "Add python.exe to PATH" ankreuzen.
        pause
        exit /b 1
    )
)

echo Pruefe auf Updates ...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check --retries 1 --timeout 8 -U -r requirements.txt
if errorlevel 1 echo Update nicht moeglich (kein Internet?) - starte mit vorhandener Version.

".venv\Scripts\python.exe" -c "import flask, yt_dlp" 2>nul
if errorlevel 1 (
    echo.
    echo Die Einrichtung ist fehlgeschlagen. Bitte Internetverbindung pruefen und erneut starten.
    pause
    exit /b 1
)

start "" ".venv\Scripts\pythonw.exe" app.py
