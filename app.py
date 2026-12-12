"""GrabKeep – lokaler Video-/Audio-Downloader mit Weboberfläche.

Läuft nur auf dem eigenen Rechner (127.0.0.1) und nutzt yt-dlp als Motor.
Start: start.bat (Windows) oder `python app.py`.
"""

import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

# Unter pythonw.exe gibt es keine Konsole – Ausgaben in eine Logdatei umleiten.
if sys.stdout is None or sys.stderr is None:
    _log = open(DATA_DIR / "grabkeep.log", "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = _log

import yt_dlp  # noqa: E402
from flask import Flask, abort, jsonify, request, send_from_directory  # noqa: E402
from yt_dlp.utils import DownloadCancelled  # noqa: E402

HOST = "127.0.0.1"
PORT = 8765
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
CONFIG_FILE = DATA_DIR / "config.json"
JOBS_FILE = DATA_DIR / "jobs.json"
MAX_HISTORY = 200
WORKERS = 2

PRESETS = {
    "best": {
        "label": "Beste Qualität",
        "opts": {"format": "bv*+ba/b", "merge_output_format": "mp4"},
    },
    "1080": {
        "label": "1080p (kompatibel)",
        "opts": {
            "format": "bv*+ba/b",
            "format_sort": ["res:1080", "vcodec:h264", "acodec:aac"],
            "merge_output_format": "mp4",
        },
    },
    "720": {
        "label": "720p (klein)",
        "opts": {
            "format": "bv*+ba/b",
            "format_sort": ["res:720", "vcodec:h264", "acodec:aac"],
            "merge_output_format": "mp4",
        },
    },
    "mp3": {
        "label": "Nur Audio (MP3)",
        "opts": {
            "format": "ba/b",
            "postprocessors": [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
                {"key": "FFmpegMetadata"},
            ],
        },
    },
}


# ---------------------------------------------------------------- Hilfen

def find_ffmpeg():
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = find_ffmpeg()


def find_js_runtimes():
    """YouTube braucht eine JavaScript-Laufzeit. deno kommt per pip mit,
    liegt dann aber im venv und nicht im PATH – deshalb hier gezielt suchen."""
    runtimes = {}
    for name, exe in (("deno", "deno"), ("node", "node"), ("bun", "bun")):
        local = Path(sys.executable).parent / (exe + (".exe" if sys.platform == "win32" else ""))
        path = str(local) if local.exists() else shutil.which(exe)
        if path:
            runtimes[name] = {"path": path}
    return runtimes


JS_RUNTIMES = find_js_runtimes()


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def default_folder():
    return str(Path.home() / "Downloads" / "GrabKeep")


config = load_json(CONFIG_FILE, {})
config.setdefault("folder", default_folder())

ERROR_HINTS = [
    (r"drm", "Dieser Inhalt ist kopiergeschützt (DRM) und kann nicht geladen werden."),
    (r"unsupported url", "Diese Seite wird nicht unterstützt."),
    (r"is not a valid url|no video (formats )?found|unable to extract", "Unter diesem Link wurde kein Video gefunden."),
    (r"private", "Das Video ist privat."),
    (r"sign in|log ?in|login required|cookies|authenticat|members-only|age.?restrict|confirm your age", "Dafür ist eine Anmeldung nötig (z. B. privat, altersbeschränkt oder nur für Mitglieder)."),
    (r"not available in your country|geo.?restrict|blocked in your", "Das Video ist in deinem Land gesperrt."),
    (r"429|too many requests|rate.?limit", "Zu viele Anfragen – die Seite bremst gerade. Später noch einmal versuchen."),
    (r"removed|deleted|unavailable|does not exist|404", "Das Video ist nicht (mehr) verfügbar."),
    (r"getaddrinfo|timed out|connection|network|unreachable", "Keine Verbindung zur Seite. Internet prüfen und noch einmal versuchen."),
    (r"ffmpeg", "ffmpeg fehlt oder ist fehlgeschlagen – bitte start.bat erneut ausführen."),
    (r"no space left|errno 28", "Der Datenträger ist voll."),
]


def friendly_error(message):
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(message or "")).strip()
    text = re.sub(r"^ERROR:\s*", "", text)
    low = text.lower()
    for pattern, hint in ERROR_HINTS:
        if re.search(pattern, low):
            return hint
    return text[:300] or "Unbekannter Fehler."


# ---------------------------------------------------------------- Aufträge

jobs = {}          # id -> dict
order = []         # ids, neueste zuerst
lock = threading.RLock()
work = queue.Queue()
ACTIVE = ("queued", "running", "confirm")


def public(job):
    return {k: v for k, v in job.items() if not k.startswith("_")}


def persist():
    with lock:
        done = [public(jobs[i]) for i in order if jobs[i]["status"] not in ACTIVE]
    save_json(JOBS_FILE, done[:MAX_HISTORY])


def restore():
    for item in load_json(JOBS_FILE, []):
        if isinstance(item, dict) and item.get("id"):
            jobs[item["id"]] = item
            order.append(item["id"])


def new_job(url, preset, playlist):
    job = {
        "id": uuid.uuid4().hex[:12],
        "url": url,
        "preset": preset,
        "preset_label": PRESETS[preset]["label"],
        "playlist": bool(playlist),
        "status": "queued",
        "title": url,
        "thumbnail": None,
        "site": None,
        "detail": "",
        "percent": 0,
        "speed": None,
        "eta": None,
        "count": None,
        "files": [],
        "failed": 0,
        "error": None,
        "created": time.time(),
        "_cancel": False,
    }
    with lock:
        jobs[job["id"]] = job
        order.insert(0, job["id"])
    work.put(job["id"])
    return job


class JobLogger:
    def __init__(self):
        self.errors = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        self.errors.append(msg)


def collect_files(info):
    if not info:
        return []
    if info.get("_type") == "playlist" or "entries" in info:
        found = []
        for entry in info.get("entries") or []:
            found.extend(collect_files(entry))
        return found
    files = [d.get("filepath") for d in info.get("requested_downloads") or []]
    return [f for f in files if f]


def run_job(job):
    log = JobLogger()

    def check_cancel():
        if job["_cancel"]:
            raise DownloadCancelled()

    def on_progress(d):
        check_cancel()
        info = d.get("info_dict") or {}
        if job["playlist"] and info.get("playlist_index"):
            total = info.get("n_entries") or job["count"] or "?"
            job["detail"] = f"{info['playlist_index']}/{total}: {info.get('title') or ''}"
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                job["percent"] = round(min(100.0, d.get("downloaded_bytes", 0) * 100 / total), 1)
            job["speed"] = d.get("speed")
            job["eta"] = d.get("eta")
        elif d.get("status") == "finished":
            job["percent"] = 100
            job["speed"] = job["eta"] = None

    def on_post(d):
        check_cancel()
        if d.get("status") == "started" and not job["playlist"]:
            job["detail"] = "Wird verarbeitet …"

    single = "%(title).150B [%(id)s].%(ext)s"
    opts = {
        "paths": {"home": config["folder"]},
        "outtmpl": {"default": ("%(playlist_title,playlist|Playlist).100B/" + single) if job["playlist"] else single},
        "windowsfilenames": True,
        "noplaylist": not job["playlist"],
        "ignoreerrors": "only_download" if job["playlist"] else False,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": log,
        "progress_hooks": [on_progress],
        "postprocessor_hooks": [on_post],
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "overwrites": False,
    }
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    if JS_RUNTIMES:
        opts["js_runtimes"] = JS_RUNTIMES
    opts.update(PRESETS[job["preset"]]["opts"])

    try:
        os.makedirs(config["folder"], exist_ok=True)
        job["detail"] = "Link wird geprüft …"
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(job["url"], download=False, process=False)
            check_cancel()
            if info:
                job["title"] = info.get("title") or job["title"]
                job["thumbnail"] = info.get("thumbnail") or job["thumbnail"]
                job["site"] = info.get("extractor_key") or info.get("ie_key") or job["site"]
                if info.get("_type") == "playlist":
                    job["count"] = info.get("playlist_count")
                    if not job["playlist"]:
                        # Ganze Playlist / ganzer Kanal: erst nachfragen.
                        job["status"] = "confirm"
                        job["detail"] = ""
                        return
            job["detail"] = "" if not job["playlist"] else "Playlist wird gelesen …"
            result = ydl.process_ie_result(info, download=True) if info else None
        job["files"] = collect_files(result)
        job["failed"] = len(log.errors) if job["playlist"] else 0
        if job["files"]:
            job["status"] = "done"
            job["percent"] = 100
            if result and not job["playlist"]:
                job["title"] = result.get("title") or job["title"]
                job["thumbnail"] = result.get("thumbnail") or job["thumbnail"]
        else:
            job["status"] = "error"
            job["error"] = friendly_error(log.errors[-1] if log.errors else "Es wurde nichts heruntergeladen.")
    except DownloadCancelled:
        job["status"] = "canceled"
    except Exception as exc:  # yt-dlp meldet fast alles als DownloadError
        if job["_cancel"]:
            job["status"] = "canceled"
        else:
            job["status"] = "error"
            job["error"] = friendly_error(log.errors[-1] if log.errors else exc)
    finally:
        job["speed"] = job["eta"] = None
        if job["status"] != "confirm":
            job["detail"] = ""


def worker():
    while True:
        job_id = work.get()
        job = jobs.get(job_id)
        if not job or job["status"] != "queued":
            continue
        if job["_cancel"]:
            job["status"] = "canceled"
        else:
            job["status"] = "running"
            run_job(job)
        persist()


# ---------------------------------------------------------------- Web

app = Flask(__name__, static_folder=None)


@app.before_request
def guard():
    # Nur der eigene Rechner darf zugreifen; schützt auch vor fremden Webseiten,
    # die heimlich Anfragen an localhost schicken (DNS-Rebinding / CSRF).
    if request.host not in ALLOWED_HOSTS:
        abort(403)
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] not in ALLOWED_HOSTS:
            abort(403)
        if not request.is_json:
            abort(415)


@app.get("/")
def index():
    return send_from_directory(APP_DIR / "static", "index.html")


@app.get("/api/state")
def state():
    with lock:
        items = [public(jobs[i]) for i in order]
    return jsonify(
        jobs=items,
        folder=config["folder"],
        presets=[{"id": k, "label": v["label"]} for k, v in PRESETS.items()],
        version=yt_dlp.version.__version__,
        ffmpeg=bool(FFMPEG),
    )


@app.post("/api/download")
def download():
    data = request.get_json(silent=True) or {}
    preset = data.get("preset")
    if preset not in PRESETS:
        return jsonify(error="Unbekanntes Format."), 400
    urls = []
    for line in str(data.get("urls") or "").split():
        if re.match(r"^https?://\S+$", line, re.I) and line not in urls:
            urls.append(line)
    if not urls:
        return jsonify(error="Bitte mindestens einen Link einfügen (beginnt mit http:// oder https://)."), 400
    if len(urls) > 100:
        return jsonify(error="Höchstens 100 Links auf einmal."), 400
    created = [new_job(u, preset, data.get("playlist")) for u in urls]
    return jsonify(added=len(created))


def get_job(job_id):
    job = jobs.get(job_id)
    if not job:
        abort(404)
    return job


@app.post("/api/jobs/<job_id>/<action>")
def job_action(job_id, action):
    job = get_job(job_id)
    if action == "cancel":
        if job["status"] in ("queued", "running"):
            job["_cancel"] = True
            if job["status"] == "queued":
                job["status"] = "canceled"
        elif job["status"] == "confirm":
            job["status"] = "canceled"
    elif action == "confirm":
        if job["status"] == "confirm":
            job.update(playlist=True, status="queued", detail="")
            work.put(job["id"])
    elif action == "retry":
        if job["status"] in ("error", "canceled"):
            job.update(status="queued", error=None, percent=0, failed=0, files=[], _cancel=False)
            work.put(job["id"])
    elif action == "remove":
        if job["status"] in ("queued", "running"):
            return jsonify(error="Läuft noch – erst abbrechen."), 400
        with lock:
            jobs.pop(job_id, None)
            if job_id in order:
                order.remove(job_id)
    elif action in ("open", "folder"):
        return open_job(job, action)
    else:
        abort(404)
    persist()
    return jsonify(ok=True)


def open_job(job, action):
    # Öffnet nur Pfade, die GrabKeep selbst heruntergeladen hat.
    existing = [f for f in job.get("files") or [] if os.path.exists(f)]
    if not existing:
        return jsonify(error="Die Datei gibt es nicht mehr (verschoben oder gelöscht)."), 404
    target = existing[0]
    if action == "open" and len(existing) > 1:
        action, target = "dir", os.path.dirname(target)
    try:
        if sys.platform == "win32":
            if action == "open" or action == "dir":
                os.startfile(target)
            else:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(target)])
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([opener, target if action == "open" else os.path.dirname(target)])
    except OSError as exc:
        return jsonify(error=str(exc)), 500
    return jsonify(ok=True)


@app.post("/api/clear")
def clear():
    with lock:
        for job_id in [i for i in order if jobs[i]["status"] not in ACTIVE]:
            jobs.pop(job_id, None)
            order.remove(job_id)
    persist()
    return jsonify(ok=True)


@app.post("/api/folder")
def set_folder():
    data = request.get_json(silent=True) or {}
    if data.get("pick"):
        folder = pick_folder()
        if not folder:
            return jsonify(folder=config["folder"], changed=False)
    else:
        folder = str(data.get("folder") or "").strip()
    if not folder or not os.path.isabs(folder):
        return jsonify(error="Bitte einen vollständigen Ordnerpfad angeben."), 400
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return jsonify(error="Der Ordner kann nicht angelegt werden."), 400
    config["folder"] = os.path.normpath(folder)
    save_json(CONFIG_FILE, config)
    return jsonify(folder=config["folder"], changed=True)


PICKER = (
    "import sys, tkinter as tk\n"
    "from tkinter import filedialog\n"
    "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
    "p = filedialog.askdirectory(parent=r, initialdir=sys.argv[1], title='Zielordner wählen')\n"
    "sys.stdout.buffer.write(p.encode('utf-8'))\n"
)


def pick_folder():
    # Eigener Prozess, weil tkinter nicht in einem Server-Thread laufen sollte.
    try:
        out = subprocess.run(
            [sys.executable, "-c", PICKER, config["folder"]],
            capture_output=True, timeout=600,
        ).stdout.decode("utf-8").strip()
    except Exception:
        return None
    return out or None


@app.post("/api/open-folder")
def open_folder():
    os.makedirs(config["folder"], exist_ok=True)
    if sys.platform == "win32":
        os.startfile(config["folder"])
    return jsonify(ok=True)


@app.post("/api/quit")
def quit_app():
    persist()
    threading.Timer(0.3, lambda: os._exit(0)).start()
    return jsonify(ok=True)


# ---------------------------------------------------------------- Start

def already_running():
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, PORT)) == 0


def main():
    url = f"http://{HOST}:{PORT}/"
    if already_running():
        webbrowser.open(url)
        return
    restore()
    for _ in range(WORKERS):
        threading.Thread(target=worker, daemon=True).start()
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    print(f"GrabKeep läuft auf {url}  (yt-dlp {yt_dlp.version.__version__})")
    app.run(host=HOST, port=PORT, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
