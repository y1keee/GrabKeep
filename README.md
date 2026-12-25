# GrabKeep

Video- und Audio-Downloader für Windows mit Weboberfläche. Link einfügen, Format wählen, herunterladen – am PC oder vom iPhone aus.

GrabKeep läuft als kleines Programm auf dem eigenen PC und wird im Browser bedient. Als Motor dient [yt-dlp](https://github.com/yt-dlp/yt-dlp), das über 1.000 Seiten unterstützt (YouTube, TikTok, Instagram, X, Reddit, Twitch, SoundCloud und viele mehr).

## Installation

1. Unter [Releases](../../releases/latest) die Datei `GrabKeep.exe` herunterladen.
2. Doppelklick. Die Oberfläche öffnet sich im Browser, neben der Uhr erscheint das GrabKeep-Symbol.

Python wird nicht gebraucht. Beim ersten Start lädt GrabKeep ffmpeg und (falls nötig) eine JavaScript-Laufzeit für YouTube nach; bei jedem Start prüft es auf ein neueres yt-dlp. Alles liegt in `%LOCALAPPDATA%\GrabKeep`.

Über das Symbol neben der Uhr lässt sich GrabKeep öffnen, mit Windows starten und beenden.

## Funktionen

- Ein Link oder viele Links auf einmal (einer pro Zeile)
- Vier Formate: beste Qualität, 1080p (iPhone-tauglich), 720p (klein), nur Audio als MP3
- Warteschlange mit Fortschritt, Geschwindigkeit und Restzeit
- Playlists und Kanäle: GrabKeep fragt nach, bevor es alles lädt
- Fertige Dateien abspielen oder im Ordner anzeigen, Verlauf der letzten Downloads
- „Nicht geklappt“ sammelt gescheiterte Links zum späteren Nachholen
- Anmelden bei TikTok, Instagram und Co. für Videos, die nur angemeldet zu sehen sind
- Helles und dunkles Design
- Zielordner frei wählbar (Standard: `Downloads\GrabKeep`)

## iPhone und andere Geräte

Der PC lädt das Video, das iPhone holt es danach ab.

1. Am PC in GrabKeep die Einstellungen öffnen, unter „iPhone und andere Geräte“ den Zugriff erlauben und ein Passwort festlegen. Fragt die Windows-Firewall nach, „Zugriff zulassen" für private Netzwerke wählen.
2. Auf dem iPhone in Safari die angezeigte Adresse öffnen (z. B. `http://192.168.2.10:8765`) und das Passwort eingeben.
3. Teilen-Symbol → „Zum Home-Bildschirm". GrabKeep erscheint als eigene App.

Fertige Videos lassen sich über „Speichern" aufs iPhone laden. Das Format „1080p (iPhone-tauglich)" liefert H.264/AAC, das die Fotos-App annimmt.

- **Über http im WLAN** landet die Datei in der Dateien-App; von dort geht es über Teilen → „Video sichern" in die Fotos.
- **Über https** (z. B. mit [Tailscale](https://tailscale.com) und `tailscale serve 8765`) öffnet GrabKeep direkt das Teilen-Menü mit „Video sichern". Damit funktioniert der Zugriff auch von unterwegs.

Der PC muss eingeschaltet sein. Ein aktives VPN auf dem PC kann den Zugriff aus dem WLAN blockieren, solange dort die Freigabe für das lokale Netzwerk ausgeschaltet ist.

## Auf einem Server (Proxmox, Raspberry Pi, …)

Läuft GrabKeep auf einem Dauergerät, muss kein PC an sein. Vom iPhone aus ist es dann jederzeit erreichbar.

1. In Proxmox einen LXC-Container mit Debian 12 oder 13 anlegen (1 Kern, 1 GB RAM und 8 GB Platte reichen).
2. In der Konsole des Containers als root ausführen:

   ```bash
   apt-get install -y wget && bash -c "$(wget -qO- https://raw.githubusercontent.com/y1keee/GrabKeep/main/install.sh)"
   ```

3. Passwort festlegen, wenn das Skript danach fragt. Am Ende zeigt es die Adresse an, z. B. `http://192.168.2.50:8765`.

Im Server-Modus braucht jeder Zugriff das Passwort. GrabKeep und yt-dlp aktualisieren sich jede Nacht selbst. Heruntergeladene Dateien löscht der Server nach 24 Stunden wieder (einstellbar über `GRABKEEP_KEEP_HOURS` in `/etc/systemd/system/grabkeep.service`, `0` schaltet das Löschen ab).

## iPhone-Kurzbefehl: Teilen → direkt in Fotos

Der bequemste Weg am iPhone: in TikTok, Instagram oder YouTube auf „Teilen" → „GrabKeep" tippen, kurz warten, das Video liegt in den Fotos. GrabKeep löscht die Datei danach bei sich wieder.

Die Einrichtung steht mit Adresse und persönlichem Schlüssel in den Einstellungen von GrabKeep unter „iPhone-Kurzbefehl". Kurzfassung:

1. Kurzbefehle-App → „+" → Name „GrabKeep", unter ⓘ „Im Share-Sheet anzeigen" einschalten.
2. Aktion „Inhalte von URL abrufen": URL `http://<adresse>:8765/api/grab`, Methode POST, Anfragetext JSON mit den Feldern `url` (Variable „Kurzbefehleingabe") und `key` (der Schlüssel aus der Oberfläche).
3. Aktion „In Fotoalbum sichern".

Optional legt ein Feld `preset` das Format fest (`1080` ist Standard, außerdem `720`, `best`, `mp3`). Der Kurzbefehl wartet auf das fertige Video; sehr lange Videos lädt man besser über die Web-App.

## Verlauf

GrabKeep merkt sich Titel und Link jedes fertigen Downloads, getrennt nach Gerät. Die Videos selbst stehen nicht im Verlauf, und er ist auf 2000 Einträge begrenzt; ältere fallen von selbst heraus.

- **Gerätename:** Beim Anmelden gibt man dem Gerät einen Namen (z. B. „iPhone"). Im Kurzbefehl setzt ein Feld `device` denselben Namen; ohne Angabe heißt das Gerät dort „Kurzbefehl".
- **Doppelte Downloads:** Hat dasselbe Gerät einen Link schon geladen, fragt die Oberfläche nach („Trotzdem laden"). Der Kurzbefehl bricht in dem Fall ab; mit dem Feld `force` = `true` lädt er trotzdem. Andere Geräte dürfen denselben Link ohne Nachfrage laden.
- **Aufräumen:** Unter „Verlauf" lassen sich einzelne Einträge, ein Gerät oder alles löschen.

## Nicht geklappt

Scheitert ein Download, bleibt der Link im Reiter „Nicht geklappt“ stehen, auch wenn er vom iPhone-Kurzbefehl kam. Dort stehen der Grund, die genaue Meldung von yt-dlp, das Gerät und die Zahl der Versuche.

- **Nochmal:** startet den Link neu, einzeln oder alle zusammen. Klappt er, verschwindet er aus der Liste.
- **Bot-Schutz:** Manche Seiten halten GrabKeep zeitweise für einen Bot. Das Video ist dann oft normal öffentlich und lässt sich später laden.
- Höchstens 500 Links; ältere fallen von selbst heraus.

## Anmelden

Manche Videos zeigt eine Seite nur angemeldet, etwa altersbeschränkte. An solchen Links steht unter „Nicht geklappt“ der Knopf „Anmelden“, alle Seiten zusammen stehen im Reiter „Anmelden“. Danach lädt GrabKeep die wartenden Links von selbst noch einmal.

- **Im Browser auf dem Server:** GrabKeep öffnet die Anmeldeseite in einem eigenen Chromium und zeigt sie in der Oberfläche. Bei TikTok reicht es, den QR-Code zu scannen. `install.sh` richtet den Browser ein (rund 500 MB; ohne: `GRABKEEP_BROWSER=0` voranstellen). Wer GrabKeep vor 1.6 installiert hat, führt `install.sh` dafür einmal erneut aus.
- **Mit Cookie-Datei:** funktioniert überall, auch mit `GrabKeep.exe`. Am PC anmelden, Cookies mit einer Browser-Erweiterung exportieren, Datei auswählen.

Die Anmeldung geht nur dann an die Seite, wenn es ohne sie nicht klappt. Nimm trotzdem ein **Zweitkonto**: Seiten können Konten sperren, die automatisch laden. Gespeichert werden nur Cookies der jeweiligen Seite, in `logins` im Datenordner und nur für den Benutzer von GrabKeep lesbar. Sie sind so viel wert wie ein Passwort. Alle Geräte, die an GrabKeep angemeldet sind, laden mit derselben Anmeldung. Ohne https gehen Eingaben im Anmelde-Browser unverschlüsselt durchs eigene WLAN.

## Sicherheit

- Ohne eingeschalteten Netzwerkzugriff ist GrabKeep nur vom eigenen PC aus erreichbar.
- Andere Geräte brauchen das Passwort; nach fünf Fehlversuchen ist die Anmeldung für fünf Minuten gesperrt.
- Den Port nicht im Router ins Internet freigeben. Für den Zugriff von unterwegs einen Tunnel wie Tailscale verwenden.

## Grenzen

- Kopiergeschützte Dienste (Netflix, Disney+, Spotify, Prime Video) werden nicht unterstützt.
- Nur angemeldet sichtbare Videos brauchen eine hinterlegte Anmeldung. Was das Konto selbst nicht sehen darf, lässt sich nicht laden.

## Aus dem Quellcode starten

`start.bat` richtet eine Python-Umgebung ein und startet GrabKeep (Python 3.10 oder neuer nötig). `build.bat` baut `dist\GrabKeep.exe`.

## Hinweis

Lade nur Inhalte herunter, an denen du die Rechte hast oder deren Download erlaubt ist, und beachte die Nutzungsbedingungen der jeweiligen Plattform.

## Lizenz

MIT, siehe [LICENSE](LICENSE). Die Schrift [Figtree](https://github.com/erikdkennedy/figtree) steht unter der SIL Open Font License, siehe [static/figtree-OFL.txt](static/figtree-OFL.txt).
