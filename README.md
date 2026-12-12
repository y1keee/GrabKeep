# GrabKeep

Lokaler Video- und Audio-Downloader mit Weboberfläche. Link einfügen, Format wählen, herunterladen.

GrabKeep läuft auf dem eigenen Rechner und wird im Browser bedient. Als Motor dient [yt-dlp](https://github.com/yt-dlp/yt-dlp), das über 1.000 Seiten unterstützt (YouTube, TikTok, Instagram, X, Reddit, Twitch, SoundCloud und viele mehr).

## Start (Windows)

1. [Python 3.10 oder neuer](https://www.python.org) installieren und dabei „Add python.exe to PATH" ankreuzen.
2. Dieses Repository herunterladen (grüner Knopf „Code" → „Download ZIP") und entpacken.
3. `start.bat` doppelklicken.

Beim ersten Start richtet sich GrabKeep selbst ein. Danach öffnet sich die Oberfläche unter `http://127.0.0.1:8765`. Bei jedem Start wird yt-dlp aktualisiert, weil ältere Versionen bei YouTube und TikTok nach einiger Zeit nicht mehr funktionieren.

Auf anderen Systemen: `pip install -r requirements.txt`, dann `python app.py`.

## Funktionen

- Ein Link oder viele Links auf einmal (einer pro Zeile)
- Vier Formate: beste Qualität, 1080p (kompatibel), 720p (klein), nur Audio als MP3
- Warteschlange mit Fortschritt, Geschwindigkeit und Restzeit; zwei Downloads laufen gleichzeitig
- Playlists und Kanäle: GrabKeep fragt nach, bevor es alles lädt
- Fertige Dateien abspielen oder im Ordner anzeigen, Verlauf der letzten Downloads
- Zielordner frei wählbar (Standard: `Downloads\GrabKeep`)
- ffmpeg wird automatisch mitinstalliert

## Grenzen

- Kopiergeschützte Dienste (Netflix, Disney+, Spotify, Prime Video) werden nicht unterstützt.
- Private oder nur nach Anmeldung sichtbare Inhalte lassen sich nicht laden.
- Das Programm ist nur vom eigenen Rechner aus erreichbar und nicht als öffentlicher Webdienst gedacht.

## Hinweis

Lade nur Inhalte herunter, an denen du die Rechte hast oder deren Download erlaubt ist, und beachte die Nutzungsbedingungen der jeweiligen Plattform.

## Lizenz

MIT, siehe [LICENSE](LICENSE).
