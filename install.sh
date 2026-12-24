#!/usr/bin/env bash
# Installiert GrabKeep als Dienst auf Debian/Ubuntu (z. B. in einem
# Proxmox-LXC-Container). Als root ausführen. Erneutes Ausführen aktualisiert.
set -euo pipefail

REPO="https://github.com/y1keee/GrabKeep"
APP=/opt/grabkeep
DATA=/var/lib/grabkeep
BROWSER=/opt/grabkeep-browser   # Chromium zum Anmelden bei TikTok & Co.

[ "$(id -u)" = 0 ] || { echo "Bitte als root ausführen."; exit 1; }

echo "==> Pakete installieren"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv ffmpeg git ca-certificates >/dev/null

echo "==> GrabKeep laden"
if [ -d "$APP/.git" ]; then
    git -C "$APP" pull -q --ff-only
else
    git clone -q "$REPO" "$APP"
fi
[ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --disable-pip-version-check -U -r "$APP/requirements-server.txt"

if [ "${GRABKEEP_BROWSER:-1}" = 1 ]; then
    echo "==> Browser zum Anmelden einrichten (rund 500 MB, dauert etwas)"
    if ! { "$APP/.venv/bin/pip" install -q --disable-pip-version-check -r "$APP/requirements-browser.txt" &&
           PLAYWRIGHT_BROWSERS_PATH="$BROWSER" "$APP/.venv/bin/python" -m playwright install --with-deps --only-shell chromium >/dev/null; }; then
        echo "    Hat nicht geklappt. GrabKeep läuft trotzdem, Anmelden geht dann per Cookie-Datei."
    fi
fi

echo "==> Benutzer und Datenordner anlegen"
id grabkeep >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin grabkeep
mkdir -p "$DATA"
chown -R grabkeep:grabkeep "$DATA"

if ! grep -q '"pw": "' "$DATA/config.json" 2>/dev/null; then
    echo "==> Passwort festlegen (damit meldest du dich am iPhone an)"
    runuser -u grabkeep -- env GRABKEEP_DATA="$DATA" "$APP/.venv/bin/python" "$APP/app.py" --set-password
fi

echo "==> Dienst einrichten"
cat > /etc/systemd/system/grabkeep.service <<EOF
[Unit]
Description=GrabKeep Downloader
After=network-online.target
Wants=network-online.target

[Service]
User=grabkeep
Environment=GRABKEEP_SERVER=1
Environment=GRABKEEP_DATA=$DATA
Environment=PYTHONUNBUFFERED=1
Environment=PLAYWRIGHT_BROWSERS_PATH=$BROWSER
ExecStart=$APP/.venv/bin/python $APP/app.py
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=full
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

# Tägliches Update: GrabKeep selbst und yt-dlp, danach Neustart.
cat > /etc/systemd/system/grabkeep-update.service <<EOF
[Unit]
Description=GrabKeep und yt-dlp aktualisieren

[Service]
Type=oneshot
ExecStart=/usr/bin/git -C $APP pull -q --ff-only
ExecStart=$APP/.venv/bin/pip install -q --disable-pip-version-check -U -r $APP/requirements-server.txt
# Nur wenn der Anmelde-Browser eingerichtet ist; ein Fehler hier stört das Update nicht.
Environment=PLAYWRIGHT_BROWSERS_PATH=$BROWSER
ExecStart=-/bin/sh -c '[ ! -d $BROWSER ] || { $APP/.venv/bin/pip install -q --disable-pip-version-check -r $APP/requirements-browser.txt && $APP/.venv/bin/python -m playwright install --only-shell chromium >/dev/null; }'
ExecStart=/usr/bin/systemctl restart grabkeep.service
EOF

cat > /etc/systemd/system/grabkeep-update.timer <<EOF
[Unit]
Description=GrabKeep täglich aktualisieren

[Timer]
OnCalendar=*-*-* 04:30:00
RandomizedDelaySec=900
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable -q --now grabkeep-update.timer
systemctl enable -q grabkeep.service
systemctl restart grabkeep.service

IP=$(hostname -I | awk '{print $1}')
echo
echo "Fertig. GrabKeep läuft unter:  http://$IP:8765"
echo "Passwort ändern:  runuser -u grabkeep -- env GRABKEEP_DATA=$DATA $APP/.venv/bin/python $APP/app.py --set-password && systemctl restart grabkeep"
echo "Protokoll:        journalctl -u grabkeep -f"
