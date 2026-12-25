"""GrabKeep – Video-/Audio-Downloader mit Weboberfläche.

Läuft auf dem eigenen Rechner (als GrabKeep.exe oder `python app.py`) und nutzt
yt-dlp als Motor. Andere Geräte im Netzwerk (z. B. ein iPhone) können die
Oberfläche nach Passwort-Anmeldung mitbenutzen.
"""

import hashlib
import importlib.abc
import importlib.machinery
import io
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
import zipfile
from pathlib import Path

APP_VERSION = "1.6.0"
FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
# Server-Modus: ohne Bildschirm auf einem Dauergerät (z. B. Linux-Container).
# Jeder Zugriff braucht dann das Passwort, es gibt keinen "lokalen" Benutzer.
SERVER = os.environ.get("GRABKEEP_SERVER") == "1" or "--server" in sys.argv
if os.environ.get("GRABKEEP_DATA"):
    DATA_DIR = Path(os.environ["GRABKEEP_DATA"])
elif FROZEN:
    DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "GrabKeep"
else:
    DATA_DIR = APP_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
TOOLS_DIR = DATA_DIR / "tools"
PYLIB_DIR = DATA_DIR / "pylib"

# Ohne Konsole (pythonw / exe) gibt es keine Ausgabe – in eine Logdatei umleiten.
if sys.stdout is None or sys.stderr is None:
    _log = open(DATA_DIR / "grabkeep.log", "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = _log


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    tmp = Path(path).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- yt-dlp laden
# Die exe enthält ein yt-dlp. Weil das schnell veraltet, lädt GrabKeep neuere
# Versionen nach DATA_DIR/pylib und zieht diese beim nächsten Start vor.

class _YtdlpOverride(importlib.abc.MetaPathFinder):
    def __init__(self, folder):
        self.folder = folder

    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("yt_dlp", "yt_dlp_ejs"):
            return importlib.machinery.PathFinder.find_spec(name, path if path is not None else [self.folder], target)
        return None


def _import_ytdlp():
    pointer = load_json(PYLIB_DIR / "current.json", {})
    folder = PYLIB_DIR / str(pointer.get("dir") or "-")
    if FROZEN and (folder / "yt_dlp" / "__init__.py").exists():
        finder = _YtdlpOverride(str(folder))
        sys.meta_path.insert(0, finder)
        try:
            import yt_dlp
            import yt_dlp.utils  # noqa: F401
            return yt_dlp
        except Exception as exc:  # nachgeladene Version passt nicht zur exe
            print("yt-dlp-Update unbrauchbar, nutze eingebaute Version:", exc)
            sys.meta_path.remove(finder)
            for mod in [m for m in sys.modules if m.split(".")[0] in ("yt_dlp", "yt_dlp_ejs")]:
                del sys.modules[mod]
    import yt_dlp
    return yt_dlp


yt_dlp = _import_ytdlp()
from flask import Flask, Response, abort, g, jsonify, make_response, request, send_file, send_from_directory  # noqa: E402
from werkzeug.security import check_password_hash, generate_password_hash  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402
from yt_dlp.utils import DownloadCancelled  # noqa: E402

import loginbrowser  # noqa: E402
import logins  # noqa: E402

PORT = int(os.environ.get("GRABKEEP_PORT") or 8765)
KEEP_HOURS = float(os.environ.get("GRABKEEP_KEEP_HOURS") or 24)   # nur Server-Modus, 0 = nie löschen
LOCAL_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
LOCAL_URL = f"http://127.0.0.1:{PORT}/"
CONFIG_FILE = DATA_DIR / "config.json"
JOBS_FILE = DATA_DIR / "jobs.json"
HISTORY_FILE = DATA_DIR / "history.json"
FAILED_FILE = DATA_DIR / "failed.json"
MAX_HISTORY = 200
MAX_LOG = 2000        # Einträge im Verlauf; ältere fallen heraus
MAX_FAILED = 500      # Einträge unter „Nicht geklappt“
WORKERS = 2
COOKIE = "grabkeep"

H264 = ["vcodec:h264", "acodec:aac"]
PRESETS = {
    "best": {
        "label": "Beste Qualität",
        "opts": {"format": "bv*+ba/b", "merge_output_format": "mp4"},
    },
    "1080": {
        "label": "1080p (iPhone-tauglich)",
        "opts": {"format": "bv*+ba/b", "format_sort": ["res:1080"] + H264, "merge_output_format": "mp4"},
    },
    "720": {
        "label": "720p (klein)",
        "opts": {"format": "bv*+ba/b", "format_sort": ["res:720"] + H264, "merge_output_format": "mp4"},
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


def default_folder():
    if SERVER:
        return str(DATA_DIR / "downloads")
    return str(Path.home() / "Downloads" / "GrabKeep")


config = load_json(CONFIG_FILE, {})
config.setdefault("folder", default_folder())
config.setdefault("lan", False)
config.setdefault("pw", None)
config.setdefault("tokens", [])
config.setdefault("devices", {})   # Token-Hash -> Gerätename
if not config.get("api_key"):
    # Schlüssel für den iPhone-Kurzbefehl (/api/grab)
    config["api_key"] = secrets.token_urlsafe(18)
    save_json(CONFIG_FILE, config)


store = logins.Store(DATA_DIR / "logins")


def save_config():
    save_json(CONFIG_FILE, config)


# ---------------------------------------------------------------- Einrichtung
# ffmpeg, eine JavaScript-Laufzeit (für YouTube) und yt-dlp-Updates.

setup = {"text": "", "update": None}
tools_ready = threading.Event()
FFMPEG = None
JS_RUNTIMES = {}
EXE = ".exe" if sys.platform == "win32" else ""


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def fetch(url, label=None, sha256=None):
    req = urllib.request.Request(url, headers={"User-Agent": "GrabKeep"})
    buf = io.BytesIO()
    with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as res:
        total = int(res.headers.get("Content-Length") or 0)
        while chunk := res.read(1 << 18):
            buf.write(chunk)
            if label:
                pct = f" {buf.tell() * 100 // total} %" if total else ""
                setup["text"] = f"{label} wird geladen …{pct}"
    data = buf.getvalue()
    if sha256 and hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("Prüfsumme stimmt nicht: " + url)
    return data


def pypi_wheel(package, version=None, platform=None):
    """Liefert (Version, Metadaten, Wheel-Inhalt) eines Pakets von PyPI, mit Prüfsumme."""
    part = f"{package}/{version}" if version else package
    meta = json.loads(fetch(f"https://pypi.org/pypi/{part}/json"))
    wheels = [u for u in meta["urls"] if u["packagetype"] == "bdist_wheel"
              and (platform is None or platform in u["filename"])]
    if not wheels:
        raise ValueError("Kein passendes Paket: " + package)
    return meta["info"], wheels[0]


def version_tuple(text):
    return tuple(int(n) for n in re.findall(r"\d+", str(text)))


def find_tool(name):
    for folder in (TOOLS_DIR, Path(sys.executable).parent):
        if (folder / (name + EXE)).exists():
            return str(folder / (name + EXE))
    return shutil.which(name)


def ensure_tools():
    global FFMPEG, JS_RUNTIMES
    try:
        FFMPEG = find_tool("ffmpeg")
        if not FFMPEG and not FROZEN:
            try:
                import imageio_ffmpeg
                FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                pass
        if not FFMPEG and sys.platform == "win32":
            TOOLS_DIR.mkdir(parents=True, exist_ok=True)
            _, wheel = pypi_wheel("imageio-ffmpeg", platform="win_amd64")
            data = fetch(wheel["url"], "ffmpeg", wheel["digests"]["sha256"])
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                member = next(n for n in z.namelist() if "/binaries/ffmpeg" in n and n.endswith(".exe"))
                (TOOLS_DIR / "ffmpeg.tmp").write_bytes(z.read(member))
            os.replace(TOOLS_DIR / "ffmpeg.tmp", TOOLS_DIR / "ffmpeg.exe")
            FFMPEG = str(TOOLS_DIR / "ffmpeg.exe")

        runtimes = {name: {"path": path} for name in ("deno", "node", "bun") if (path := find_tool(name))}
        if not runtimes and sys.platform == "win32":
            TOOLS_DIR.mkdir(parents=True, exist_ok=True)
            data = fetch("https://github.com/denoland/deno/releases/latest/download/"
                         "deno-x86_64-pc-windows-msvc.zip", "JavaScript-Laufzeit")
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                (TOOLS_DIR / "deno.tmp").write_bytes(z.read("deno.exe"))
            os.replace(TOOLS_DIR / "deno.tmp", TOOLS_DIR / "deno.exe")
            runtimes = {"deno": {"path": str(TOOLS_DIR / "deno.exe")}}
        JS_RUNTIMES = runtimes
    except Exception as exc:
        print("Einrichtung fehlgeschlagen:", exc)
    finally:
        setup["text"] = ""
        tools_ready.set()
    if FROZEN:
        try:
            update_ytdlp()
        except Exception as exc:
            print("yt-dlp-Update fehlgeschlagen:", exc)


def update_ytdlp():
    info, wheel = pypi_wheel("yt-dlp")
    latest = info["version"]
    if version_tuple(latest) <= version_tuple(yt_dlp.version.__version__):
        return
    target = PYLIB_DIR / f"yt-dlp-{latest}"
    tmp = PYLIB_DIR / "incoming"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    zipfile.ZipFile(io.BytesIO(fetch(wheel["url"], sha256=wheel["digests"]["sha256"]))).extractall(tmp)
    ejs = re.search(r"yt-dlp-ejs\s*==\s*([\w.]+)", " ".join(info.get("requires_dist") or []))
    if ejs:
        _, ejs_wheel = pypi_wheel("yt-dlp-ejs", ejs.group(1))
        zipfile.ZipFile(io.BytesIO(fetch(ejs_wheel["url"], sha256=ejs_wheel["digests"]["sha256"]))).extractall(tmp)
    shutil.rmtree(target, ignore_errors=True)
    os.replace(tmp, target)
    save_json(PYLIB_DIR / "current.json", {"dir": target.name, "version": latest})
    for old in PYLIB_DIR.iterdir():
        if old.is_dir() and old != target:
            shutil.rmtree(old, ignore_errors=True)
    setup["update"] = latest


ERROR_HINTS = [
    (r"drm", "Dieser Inhalt ist kopiergeschützt (DRM) und kann nicht geladen werden."),
    (r"unsupported url", "Diese Seite wird nicht unterstützt."),
    (r"is not a valid url|no video (formats )?found|unable to extract", "Unter diesem Link wurde kein Video gefunden."),
    # Vor „Anmeldung nötig“: Hier hält die Seite GrabKeep für einen Bot oder
    # bremst, das Video selbst ist oft ganz normal öffentlich.
    (r"not a bot|captcha|ip address is blocked|empty media response|js challenge",
     "Die Seite blockt GrabKeep gerade (Bot-Schutz). Das Video kann trotzdem öffentlich sein. Später noch einmal versuchen."),
    (r"\b429\b|too many requests|rate.?limit",
     "Zu viele Anfragen – die Seite bremst gerade. Später noch einmal versuchen."),
    (r"private", "Das Video ist privat."),
    (r"members-only|join this channel", "Das Video ist nur für Mitglieder."),
    (r"confirm your age|age.?restrict|comfortable for some audiences|inappropriate",
     "Das Video ist altersbeschränkt. Die Seite zeigt es nur angemeldet."),
    (r"sign in|log ?in|login required|cookies|authenticat|registered users",
     "Die Seite zeigt das Video nur angemeldet."),
    (r"not available in your country|geo.?restrict|blocked in your", "Das Video ist in deinem Land gesperrt."),
    (r"removed|deleted|unavailable|does not exist|404", "Das Video ist nicht (mehr) verfügbar."),
    (r"getaddrinfo|timed out|connection|network|unreachable", "Keine Verbindung zur Seite. Internet prüfen und noch einmal versuchen."),
    (r"ffmpeg", "ffmpeg fehlt oder ist fehlgeschlagen – GrabKeep bitte neu starten."),
    (r"no space left|errno 28", "Der Datenträger ist voll."),
]


def raw_error(message):
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(message or "")).strip()
    return re.sub(r"^ERROR:\s*", "", text)


def friendly_error(message):
    text = raw_error(message)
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
NO_NAME = "Unbenannt"


def public(job):
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    out["names"] = [os.path.basename(f) for f in job.get("files") or []]
    out["login"] = login_hint(job) if job["status"] in ("error", "done") else None
    return out


def login_hint(entry):
    """Für den Knopf „Anmelden“ an gescheiterten Links."""
    key = logins.site_key(entry["url"]) if logins.needs_login(entry.get("raw")) else None
    if not key:
        return None
    return {"site": key, "label": logins.site_info(key)["label"], "have": store.has(key)}


def persist():
    with lock:
        done = [{k: v for k, v in jobs[i].items() if not k.startswith("_")}
                for i in order if jobs[i]["status"] not in ACTIVE]
    save_json(JOBS_FILE, done[:MAX_HISTORY])


def restore():
    for item in load_json(JOBS_FILE, []):
        if isinstance(item, dict) and item.get("id"):
            jobs[item["id"]] = item
            order.append(item["id"])


# Verlauf: merkt sich Titel und Link fertiger Downloads je Gerät, damit
# nichts doppelt geladen wird. Die Videos selbst stehen hier nicht drin.
history = [e for e in load_json(HISTORY_FILE, []) if isinstance(e, dict) and e.get("id")]
hist = {"rev": 0}
TRACKING = re.compile(r"^(utm_\w+|si|igsh|igshid|feature|fbclid|gclid|is_from_webapp|sender_device|share_id|_r|_t|pp)$", re.I)


def url_key(url):
    """Link ohne Tracking-Anhängsel, zum Wiedererkennen."""
    try:
        p = urllib.parse.urlsplit(str(url).strip())
        host = re.sub(r"^(www|m|mobile)\.", "", (p.hostname or "").lower())
        query = urllib.parse.urlencode([(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
                                        if not TRACKING.match(k)])
        return "url:" + host + p.path.rstrip("/") + ("?" + query if query else "")
    except ValueError:
        return "url:" + str(url)


def info_key(info):
    name = info.get("extractor_key") or info.get("ie_key")
    if name and info.get("id"):
        return f"id:{name}:{info['id']}".lower()
    return None


def find_dup(device, keys):
    with lock:
        for entry in history:
            if entry.get("device") == device and keys & set(entry.get("keys") or []):
                return entry
    return None


def save_history():
    hist["rev"] += 1
    save_json(HISTORY_FILE, history)


def add_history(job):
    keys = job_keys(job)
    entry = {
        "id": uuid.uuid4().hex[:12],
        "url": job["url"],
        "title": job["title"],
        "site": job.get("site"),
        "preset": job["preset_label"],
        "device": job.get("device") or NO_NAME,
        "time": time.time(),
        "keys": sorted(keys),
    }
    with lock:
        # Ein Link steht je Gerät nur einmal im Verlauf, mit dem neuesten Datum.
        history[:] = [entry] + [e for e in history
                                if not (e.get("device") == entry["device"] and keys & set(e.get("keys") or []))]
        del history[MAX_LOG:]
        save_history()


# „Nicht geklappt“: Links, deren Download gescheitert ist. Sie bleiben stehen,
# bis der Link doch noch klappt oder jemand sie entfernt.
failed = [e for e in load_json(FAILED_FILE, []) if isinstance(e, dict) and e.get("id") and e.get("url")]
fail = {"rev": 0}


def save_failed():
    fail["rev"] += 1
    save_json(FAILED_FILE, failed)


def job_keys(job):
    return set(job.get("_keys") or ()) | {url_key(job["url"])}


def add_failed(job, error=None):
    keys = job_keys(job)
    now = time.time()
    with lock:
        # Ein Link steht nur einmal da, egal wie oft und von wo er versucht wurde.
        old = [e for e in failed if keys & set(e.get("keys") or [])]
        title = job["title"]
        if title == job["url"]:
            title = next((e["title"] for e in old if e.get("title") and e["title"] != e["url"]), title)
        entry = {
            "id": old[0]["id"] if old else uuid.uuid4().hex[:12],
            "url": job["url"],
            "title": title,
            "site": job.get("site") or next((e["site"] for e in old if e.get("site")), None),
            "preset": job["preset"],
            "preset_label": job["preset_label"],
            "playlist": bool(job.get("playlist")),
            "device": job.get("device") or NO_NAME,
            "error": error or job.get("error") or "Unbekannter Fehler.",
            "raw": "" if error else (job.get("raw") or "")[:1000],
            "first": min([e.get("first") or now for e in old], default=now),
            "time": now,
            "tries": sum(e.get("tries") or 1 for e in old) + 1,
            "keys": sorted(keys.union(*(e.get("keys") or [] for e in old))),
        }
        failed[:] = [entry] + [e for e in failed if e not in old]
        del failed[MAX_FAILED:]
        save_failed()


def clear_failed(job):
    keys = job_keys(job)
    with lock:
        rest = [e for e in failed if not keys & set(e.get("keys") or [])]
        if len(rest) != len(failed):
            failed[:] = rest
            save_failed()


def note_result(job):
    """Nach jedem Auftrag: Verlauf und „Nicht geklappt“ nachführen."""
    if job["status"] == "done":
        add_history(job)
        if job.get("failed"):
            n = job["failed"]
            add_failed(dict(job, error="Aus der Playlist hat 1 Video nicht geklappt." if n == 1
                            else f"Aus der Playlist haben {n} Videos nicht geklappt."))
        else:
            clear_failed(job)
    elif job["status"] == "error":
        add_failed(job)


def new_job(url, preset, playlist, device=None, force=False):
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
        "raw": "",         # Originalmeldung zu error
        "created": time.time(),
        "device": device or NO_NAME,
        "dup": None,
        "_cancel": False,
        "_force": bool(force),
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
    """Erst ohne Anmeldung, das schont das Konto. Nur wenn die Seite eine
    verlangt und eine hinterlegt ist, noch einmal mit ihr."""
    key = logins.site_key(job["url"])
    if attempt(job, key if key and store.has(key) else None, False):
        job.update(detail="Neuer Versuch mit deiner Anmeldung …", percent=0, failed=0, raw="")
        attempt(job, key, True)


def attempt(job, login, use_login):
    """Ein Anlauf. True heißt: Mit der hinterlegten Anmeldung könnte es klappen."""
    log = JobLogger()
    jar, stamp = store.open(login) if use_login else (None, None)

    def try_login(message):
        return bool(login and not use_login and logins.needs_login(message))

    def fail(message):
        job.update(error=friendly_error(message), raw=raw_error(message)[:1000])
        if jar and logins.needs_login(message):
            label = logins.site_info(login)["label"]
            job["error"] = f"Deine Anmeldung bei {label} gilt nicht mehr oder reicht für dieses Video nicht."
            store.report(login, stamp, False)
        job["status"] = "error"

    def check_cancel():
        if job.get("_cancel"):
            raise DownloadCancelled()

    def is_dup():
        # Schon einmal von diesem Gerät geladen: erst nachfragen.
        hit = None if job.get("_force") else find_dup(job.get("device") or NO_NAME, job["_keys"])
        if hit:
            job.update(status="confirm", detail="", dup={"time": hit.get("time"), "device": hit.get("device")})
            if job["title"] == job["url"]:
                job["title"] = hit.get("title") or job["title"]
        return bool(hit)

    job["_keys"] = {url_key(job["url"])}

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
    opts.update(PRESETS[job["preset"]]["opts"])

    try:
        if not tools_ready.is_set():
            job["detail"] = "Einrichtung läuft noch …"
            while not tools_ready.wait(0.5):
                check_cancel()
        if FFMPEG:
            opts["ffmpeg_location"] = FFMPEG
        if JS_RUNTIMES:
            opts["js_runtimes"] = JS_RUNTIMES
        if jar:
            opts["cookiefile"] = jar
        os.makedirs(config["folder"], exist_ok=True)
        if is_dup():
            return
        job["detail"] = "Link wird geprüft …"
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(job["url"], download=False, process=False)
            check_cancel()
            # Kurzlinks (z. B. vm.tiktok.com) bis zum eigentlichen Video auflösen,
            # damit dasselbe Video unter anderem Link wiedererkannt wird.
            hops = 0
            while info and info.get("_type") == "url" and info.get("url") and hops < 3:
                hops += 1
                job["_keys"].add(url_key(info["url"]))
                info = ydl.extract_info(info["url"], download=False, process=False, ie_key=info.get("ie_key"))
                check_cancel()
            if info:
                if info_key(info):
                    job["_keys"].add(info_key(info))
                if is_dup():
                    return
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
            if jar and result and not log.errors:
                store.report(login, stamp, True, ydl.cookiejar)
        if any(try_login(m) for m in log.errors):
            return True
        job["files"] = collect_files(result)
        job["failed"] = len(log.errors) if job["playlist"] else 0
        if job["failed"]:
            job["raw"] = "\n".join(raw_error(m) for m in log.errors)[:1000]
        if job["files"]:
            job["status"] = "done"
            job["percent"] = 100
            if result and not job["playlist"]:
                if info_key(result):
                    job["_keys"].add(info_key(result))
                job["title"] = result.get("title") or job["title"]
                job["thumbnail"] = result.get("thumbnail") or job["thumbnail"]
        else:
            fail(log.errors[-1] if log.errors else "Es wurde nichts heruntergeladen.")
    except DownloadCancelled:
        job["status"] = "canceled"
    except Exception as exc:  # yt-dlp meldet fast alles als DownloadError
        if job.get("_cancel"):
            job["status"] = "canceled"
        else:
            message = log.errors[-1] if log.errors else exc
            if try_login(message):
                return True
            fail(message)
            print(f"Fehler bei {job['url']}: {job['raw']}")
    finally:
        job["speed"] = job["eta"] = None
        if job["status"] != "confirm":
            job["detail"] = ""
    return False


def worker():
    while True:
        job_id = work.get()
        job = jobs.get(job_id)
        if not job or job["status"] != "queued":
            continue
        if job.get("_cancel"):
            job["status"] = "canceled"
        else:
            job["status"] = "running"
            run_job(job)
        job["finished"] = time.time()
        try:
            note_result(job)
        except Exception as exc:
            print("Verlauf konnte nicht gespeichert werden:", exc)
        persist()


def cleanup_loop():
    """Server-Modus: fertige Downloads nach KEEP_HOURS wieder löschen, damit
    die Platte nicht vollläuft. Betrifft nur Dateien, die GrabKeep selbst lud."""
    while True:
        limit = time.time() - KEEP_HOURS * 3600
        with lock:
            old = [jobs[i] for i in order if jobs[i]["status"] not in ACTIVE
                   and (jobs[i].get("finished") or jobs[i].get("created") or 0) < limit]
        for job in old:
            for path in job.get("files") or []:
                try:
                    os.remove(path)
                except OSError:
                    pass
            forget(job["id"])
        if old:
            persist()
        time.sleep(900)


# ---------------------------------------------------------------- Zugriff

app = Flask(__name__, static_folder=None)
PUBLIC_PATHS = {"/", "/manifest.json", "/icon-180.png", "/icon-512.png", "/api/login", "/api/grab"}
FONT_WEIGHTS = (400, 500, 600, 700)
PUBLIC_PATHS |= {f"/figtree-{w}.woff2" for w in FONT_WEIGHTS}
GRAB_TIMEOUT = 15 * 60
login_fails = {}   # ip -> [anzahl, gesperrt_bis]


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def is_local():
    # Nur Aufrufe vom eigenen Rechner unter der localhost-Adresse gelten als
    # vertraut. Die Host-Prüfung wehrt fremde Webseiten ab, die per
    # DNS-Rebinding an den lokalen Server heranwollen.
    return not SERVER and request.remote_addr in ("127.0.0.1", "::1") and request.host in LOCAL_HOSTS


@app.before_request
def guard():
    g.local = is_local()
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != request.host:
            abort(403)
        if not request.is_json:
            abort(415)
    if g.local:
        return None
    if not ((SERVER or config["lan"]) and config["pw"]):
        abort(403)
    if request.path in PUBLIC_PATHS:
        return None
    token = request.cookies.get(COOKIE)
    if not token or token_hash(token) not in config["tokens"]:
        return jsonify(error="Bitte anmelden.", login=True), 401
    return None


def local_only():
    if not g.local:
        abort(403)


def clean_name(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()[:30]


def current_device():
    if g.local:
        return "Dieser PC"
    token = request.cookies.get(COOKIE)
    return config["devices"].get(token_hash(token)) if token else None


@app.post("/api/device")
def set_device():
    name = clean_name((request.get_json(silent=True) or {}).get("name"))
    token = request.cookies.get(COOKIE)
    if g.local or not token:
        abort(403)
    if not name:
        return jsonify(error="Bitte einen Namen eingeben."), 400
    config["devices"][token_hash(token)] = name
    save_config()
    return jsonify(ok=True)


@app.post("/api/login")
def login():
    ip = request.remote_addr
    fails = login_fails.setdefault(ip, [0, 0])
    if time.time() < fails[1]:
        return jsonify(error="Zu viele Fehlversuche. Bitte ein paar Minuten warten."), 429
    data = request.get_json(silent=True) or {}
    password = str(data.get("password") or "")
    if not config["pw"] or not check_password_hash(config["pw"], password):
        fails[0] += 1
        if fails[0] >= 5:
            login_fails[ip] = [0, time.time() + 300]
        return jsonify(error="Falsches Passwort."), 401
    login_fails.pop(ip, None)
    token = secrets.token_urlsafe(32)
    config["tokens"] = (config["tokens"] + [token_hash(token)])[-20:]
    config["devices"] = {h: n for h, n in config["devices"].items() if h in config["tokens"]}
    if clean_name(data.get("device")):
        config["devices"][token_hash(token)] = clean_name(data.get("device"))
    save_config()
    res = make_response(jsonify(ok=True))
    res.set_cookie(COOKIE, token, max_age=365 * 86400, httponly=True, samesite="Lax")
    return res


def lan_addresses():
    found = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.255.255", 1))   # sendet nichts, ermittelt nur die Route
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    private = [ip for ip in dict.fromkeys(found)
               if re.match(r"^(192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)", ip)]
    private.sort(key=lambda ip: not ip.startswith("192.168."))
    return [f"http://{ip}:{PORT}" for ip in private]


@app.post("/api/access")
def set_access():
    local_only()
    data = request.get_json(silent=True) or {}
    password = str(data.get("password") or "")
    if password:
        if len(password) < 6:
            return jsonify(error="Das Passwort braucht mindestens 6 Zeichen."), 400
        config["pw"] = generate_password_hash(password)
        config["tokens"] = []   # alle Geräte müssen sich neu anmelden
    enabled = bool(data.get("enabled"))
    if enabled and not config["pw"]:
        return jsonify(error="Bitte zuerst ein Passwort festlegen."), 400
    changed = enabled != config["lan"]
    config["lan"] = enabled
    save_config()
    if changed:
        threading.Timer(0.4, restart_server).start()
    return jsonify(ok=True)


# ---------------------------------------------------------------- Seiten & API

def make_icon(size):
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (size, size), "#0a6cff")
    d = ImageDraw.Draw(img)
    u = size / 32
    w = max(1, round(2.8 * u))
    d.line([(16 * u, 7 * u), (16 * u, 19 * u)], fill="white", width=w)
    d.line([(10.5 * u, 13.5 * u), (16 * u, 19 * u), (21.5 * u, 13.5 * u)], fill="white", width=w, joint="curve")
    d.line([(9 * u, 24 * u), (23 * u, 24 * u)], fill="white", width=w)
    return img


_icons = {}


@app.get("/icon-<int:size>.png")
def icon(size):
    if size not in (180, 512):
        abort(404)
    if size not in _icons:
        buf = io.BytesIO()
        make_icon(size).save(buf, "PNG")
        _icons[size] = buf.getvalue()
    res = make_response(_icons[size])
    res.headers["Content-Type"] = "image/png"
    res.headers["Cache-Control"] = "max-age=86400"
    return res


@app.get("/manifest.json")
def manifest():
    return jsonify(
        name="GrabKeep", short_name="GrabKeep", start_url="/", display="standalone",
        background_color="#0c0c0e", theme_color="#0c0c0e",
        icons=[{"src": "/icon-180.png", "sizes": "180x180", "type": "image/png"},
               {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}],
    )


@app.get("/figtree-<int:weight>.woff2")
def font(weight):
    if weight not in FONT_WEIGHTS:
        abort(404)
    res = send_from_directory(RES_DIR / "static", f"figtree-latin-{weight}-normal.woff2", mimetype="font/woff2")
    res.headers["Cache-Control"] = "max-age=2592000"
    return res


@app.get("/")
def index():
    res = send_from_directory(RES_DIR / "static", "index.html")
    res.headers["Cache-Control"] = "no-cache"
    return res


@app.get("/api/state")
def state():
    with lock:
        items = [public(jobs[i]) for i in order]
    out = dict(
        jobs=items,
        local=g.local,
        server=SERVER,
        keep_hours=KEEP_HOURS if SERVER else 0,
        presets=[{"id": k, "label": v["label"]} for k, v in PRESETS.items()],
        version=APP_VERSION,
        ytdlp=yt_dlp.version.__version__,
        ytdlp_update=setup["update"],
        setup=setup["text"],
        ffmpeg=bool(FFMPEG) or not tools_ready.is_set(),
        api_key=config["api_key"],
        device=current_device(),
        history_rev=hist["rev"],
        failed_rev=fail["rev"],
        failed_count=len(failed),
        login_rev=store.rev,
    )
    if g.local:
        out.update(folder=config["folder"], lan=config["lan"], has_pw=bool(config["pw"]),
                   addresses=lan_addresses())
    else:
        for job in out["jobs"]:
            job.pop("files", None)   # Pfade des PCs gehen andere Geräte nichts an
    return jsonify(out)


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
    device = current_device()
    created = [new_job(u, preset, data.get("playlist"), device) for u in urls]
    return jsonify(added=len(created))


def drop_job(job):
    """Auftrag samt seiner heruntergeladenen Dateien entfernen."""
    for path in job.get("files") or []:
        try:
            os.remove(path)
        except OSError:
            pass
    forget(job["id"])
    persist()


@app.post("/api/grab")
def grab():
    """Für den iPhone-Kurzbefehl: nimmt einen Link an, wartet auf den Download
    und liefert die fertige Datei zurück. Danach wird sie hier gelöscht."""
    ip = request.remote_addr
    fails = login_fails.setdefault(ip, [0, 0])
    if time.time() < fails[1]:
        return jsonify(error="Zu viele Fehlversuche. Bitte ein paar Minuten warten."), 429
    data = request.get_json(silent=True) or {}
    key = str(data.get("key") or "") or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not key or not secrets.compare_digest(key.encode(), config["api_key"].encode()):
        fails[0] += 1
        if fails[0] >= 5:
            login_fails[ip] = [0, time.time() + 300]
        return jsonify(error="Falscher Schlüssel."), 401
    login_fails.pop(ip, None)
    link = re.search(r"https?://\S+", str(data.get("url") or ""))
    if not link:
        return jsonify(error="Kein Link erhalten."), 400
    preset = data.get("preset") if data.get("preset") in PRESETS else "1080"
    job = new_job(link.group(0), preset, False, clean_name(data.get("device")) or "Kurzbefehl", data.get("force"))
    deadline = time.time() + GRAB_TIMEOUT
    while job["status"] in ("queued", "running") and time.time() < deadline:
        time.sleep(0.4)
    if job["status"] in ("queued", "running"):
        job["_cancel"] = True
        message = "Der Download hat zu lange gedauert."
        add_failed(job, message + " Lange Videos besser hier im Browser laden.")
        return jsonify(error=message), 504
    files = [f for f in job.get("files") or [] if os.path.isfile(f)]
    if job["status"] == "confirm" and job.get("dup"):
        when = time.strftime("%d.%m.%Y", time.localtime(job["dup"].get("time") or 0))
        drop_job(job)
        return jsonify(error=f"Schon am {when} geladen."), 409
    if job["status"] != "done" or not files:
        message = ("Das ist eine Playlist – bitte einen einzelnen Video-Link teilen."
                   if job["status"] == "confirm" else job.get("error") or "Download fehlgeschlagen.")
        if job["status"] == "confirm":
            add_failed(job, "Der Link ist eine Playlist. Der Kurzbefehl kann nur einzelne Videos.")
        hint = login_hint(job)
        if hint and not hint["have"]:
            message += f" In GrabKeep unter „Nicht geklappt“ bei {hint['label']} anmelden."
        drop_job(job)
        return jsonify(error=message), 422
    path = files[0]

    def stream():
        # Eigener Generator statt send_file, damit die Datei nach der
        # Übertragung (oder einem Abbruch) sicher gelöscht wird.
        try:
            with open(path, "rb") as f:
                while chunk := f.read(1 << 20):
                    yield chunk
        finally:
            drop_job(job)

    res = Response(stream(), mimetype=mimetypes.guess_type(path)[0] or "application/octet-stream")
    res.headers["Content-Length"] = str(os.path.getsize(path))
    res.headers.set("Content-Disposition", "attachment", filename=os.path.basename(path))
    return res


@app.get("/api/history")
def get_history():
    with lock:
        items = [{k: v for k, v in e.items() if k != "keys"} for e in history]
    return jsonify(items=items, device=current_device() or NO_NAME, max=MAX_LOG)


@app.post("/api/history/delete")
def delete_history():
    data = request.get_json(silent=True) or {}
    with lock:
        if data.get("id"):
            history[:] = [e for e in history if e.get("id") != data["id"]]
        elif data.get("all"):
            device = data.get("device")
            history[:] = [e for e in history if device and e.get("device") != device]
        else:
            return jsonify(error="Nichts ausgewählt."), 400
        save_history()
    return jsonify(ok=True)


@app.get("/api/failed")
def get_failed():
    with lock:
        items = [dict({k: v for k, v in e.items() if k != "keys"}, login=login_hint(e)) for e in failed]
    return jsonify(items=items, max=MAX_FAILED)


@app.post("/api/failed/retry")
def retry_failed():
    data = request.get_json(silent=True) or {}
    with lock:
        picked = [e for e in failed if data.get("all") or e["id"] == data.get("id")]
        if not picked:
            return jsonify(error="Den Eintrag gibt es nicht mehr."), 404
        started = retry_entries(picked, current_device())
    if not started:
        return jsonify(error="Der Link wird gerade schon geladen."), 409
    return jsonify(started=started)


def retry_entries(picked, device):
    with lock:
        busy = {url_key(jobs[i]["url"]) for i in order if jobs[i]["status"] in ACTIVE}
        started = 0
        for e in reversed(picked):   # neueste landen oben in der Liste
            key = url_key(e["url"])
            if key in busy:
                continue
            busy.add(key)
            # Der alte Fehlversuch muss nicht zusätzlich unter Downloads stehen.
            for i in [i for i in order if jobs[i]["status"] in ("error", "canceled") and url_key(jobs[i]["url"]) == key]:
                forget(i)
            preset = e.get("preset") if e.get("preset") in PRESETS else "1080"
            job = new_job(e["url"], preset, e.get("playlist"), device, force=True)
            job["title"] = e.get("title") or e["url"]
            started += 1
    return started


# ---------------------------------------------------------------- Anmeldungen

def login_saver(device):
    def save(key, cookies):
        store.save(key, cookies, device)
        # Was nur an der Anmeldung lag, gleich noch einmal holen.
        with lock:
            waiting = [e for e in failed if (login_hint(e) or {}).get("site") == key]
            retry_entries(waiting, device)
    return save


def login_site():
    key = (request.get_json(silent=True) or {}).get("site")
    if not logins.valid_site(key):
        abort(400)
    return key


@app.get("/api/logins")
def get_logins():
    with lock:
        waiting = [h["site"] for h in map(login_hint, failed) if h]
    keys = list(dict.fromkeys([*logins.SITES, *store.index, *waiting]))
    sites = []
    for key in keys:
        entry = store.index.get(key) or {}
        info = logins.site_info(key)
        sites.append({"site": key, "label": info["label"], "url": info["url"], "have": bool(entry),
                      "saved": entry.get("saved"), "device": entry.get("device"), "expires": entry.get("expires"),
                      "rejected": bool(entry.get("rejected")), "waiting": waiting.count(key)})
    return jsonify(sites=sites, browser=loginbrowser.available())


@app.post("/api/logins/save")
def save_login():
    key = login_site()
    text = str((request.get_json(silent=True) or {}).get("text") or "")
    if len(text) > 2_000_000:
        return jsonify(error="Die Datei ist zu groß."), 400
    try:
        login_saver(current_device())(key, logins.parse(text))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@app.post("/api/logins/delete")
def delete_login():
    store.delete(login_site())
    return jsonify(ok=True)


@app.post("/api/browser/start")
def browser_start():
    key = login_site()
    data = request.get_json(silent=True) or {}
    if not loginbrowser.available():
        return jsonify(error="Auf diesem Gerät ist der Anmelde-Browser nicht eingerichtet."), 400
    try:
        size = int(data.get("width") or 900), int(data.get("height") or 700)
    except (TypeError, ValueError):
        abort(400)
    return jsonify(loginbrowser.start(key, *size, data.get("touch"), login_saver(current_device())).public())


def browser_session():
    session = loginbrowser.current()
    if not session:
        abort(404)
    session.seen = time.time()
    return session


@app.get("/api/browser")
def browser_state():
    return jsonify(browser_session().public())


@app.get("/api/browser/frame")
def browser_frame():
    frame = browser_session().frame
    res = make_response(frame, 200 if frame else 204)
    res.headers["Content-Type"] = "image/jpeg"
    res.headers["Cache-Control"] = "no-store"
    return res


@app.post("/api/browser/input")
def browser_input():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    browser_session().send(data)
    return jsonify(ok=True)


@app.post("/api/browser/stop")
def browser_stop():
    loginbrowser.stop()
    return jsonify(ok=True)


@app.post("/api/failed/delete")
def delete_failed():
    data = request.get_json(silent=True) or {}
    if not data.get("id") and not data.get("all"):
        return jsonify(error="Nichts ausgewählt."), 400
    with lock:
        failed[:] = [] if data.get("all") else [e for e in failed if e["id"] != data["id"]]
        save_failed()
    return jsonify(ok=True)


def get_job(job_id):
    job = jobs.get(job_id)
    if not job:
        abort(404)
    return job


def forget(job_id):
    with lock:
        jobs.pop(job_id, None)
        if job_id in order:
            order.remove(job_id)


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
            if job.get("dup"):
                job.update(dup=None, _force=True, status="queued", detail="")
            else:
                job.update(playlist=True, status="queued", detail="")
            work.put(job["id"])
    elif action == "retry":
        if job["status"] in ("error", "canceled"):
            job.update(status="queued", error=None, raw="", percent=0, failed=0, files=[], _cancel=False)
            work.put(job["id"])
    elif action in ("remove", "delete"):
        if job["status"] in ("queued", "running"):
            return jsonify(error="Läuft noch – erst abbrechen."), 400
        if action == "delete":
            # Löscht nur Dateien, die dieser Auftrag selbst heruntergeladen hat.
            for path in job.get("files") or []:
                try:
                    os.remove(path)
                except OSError:
                    pass
        forget(job_id)
    elif action in ("open", "folder"):
        local_only()
        return open_job(job, action)
    else:
        abort(404)
    persist()
    return jsonify(ok=True)


@app.get("/api/jobs/<job_id>/file/<int:n>")
def job_file(job_id, n):
    files = get_job(job_id).get("files") or []
    if n >= len(files) or not os.path.isfile(files[n]):
        return jsonify(error="Die Datei gibt es nicht mehr (verschoben oder gelöscht)."), 404
    return send_file(files[n], conditional=True, as_attachment=bool(request.args.get("dl")),
                     download_name=os.path.basename(files[n]))


def open_job(job, action):
    existing = [f for f in job.get("files") or [] if os.path.exists(f)]
    if not existing:
        return jsonify(error="Die Datei gibt es nicht mehr (verschoben oder gelöscht)."), 404
    target = existing[0]
    if action == "open" and len(existing) > 1:
        action, target = "dir", os.path.dirname(target)
    try:
        if sys.platform == "win32":
            if action in ("open", "dir"):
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
    local_only()
    folder = pick_folder()
    if not folder:
        return jsonify(folder=config["folder"], changed=False)
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return jsonify(error="Der Ordner kann nicht angelegt werden."), 400
    config["folder"] = os.path.normpath(folder)
    save_config()
    return jsonify(folder=config["folder"], changed=True)


def pick_folder():
    result = []

    def ask():
        # Eigener Thread mit eigenem Tk – tkinter verträgt keine Server-Threads.
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            result.append(filedialog.askdirectory(parent=root, initialdir=config["folder"], title="Zielordner wählen"))
            root.destroy()
        except Exception as exc:
            print("Ordnerauswahl fehlgeschlagen:", exc)

    t = threading.Thread(target=ask)
    t.start()
    t.join(600)
    return result[0] if result and result[0] else None


@app.post("/api/open-folder")
def open_folder():
    local_only()
    os.makedirs(config["folder"], exist_ok=True)
    if sys.platform == "win32":
        os.startfile(config["folder"])
    return jsonify(ok=True)


@app.post("/api/quit")
def quit_api():
    local_only()
    threading.Timer(0.3, shutdown).start()
    return jsonify(ok=True)


# ---------------------------------------------------------------- Start

server = None
tray = None


def start_server():
    global server
    host = "0.0.0.0" if SERVER or (config["lan"] and config["pw"]) else "127.0.0.1"
    server = make_server(host, PORT, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"GrabKeep {APP_VERSION} lauscht auf {host}:{PORT} (yt-dlp {yt_dlp.version.__version__})")


def restart_server():
    server.shutdown()
    server.server_close()
    start_server()


def shutdown():
    persist()
    if tray:
        try:
            tray.stop()
        except Exception:
            pass
    os._exit(0)


def already_running():
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_enabled():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return bool(winreg.QueryValueEx(key, "GrabKeep")[0])
    except OSError:
        return False


def toggle_autostart():
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if autostart_enabled():
            winreg.DeleteValue(key, "GrabKeep")
        else:
            winreg.SetValueEx(key, "GrabKeep", 0, winreg.REG_SZ, f'"{sys.executable}" --tray')


def run_tray():
    """Symbol im Infobereich; blockiert bis zum Beenden. False, wenn nicht verfügbar."""
    global tray
    try:
        import pystray
    except Exception:
        return False
    items = [pystray.MenuItem("GrabKeep öffnen", lambda: webbrowser.open(LOCAL_URL), default=True)]
    if FROZEN and sys.platform == "win32":
        items.append(pystray.MenuItem("Mit Windows starten", lambda: toggle_autostart(),
                                      checked=lambda item: autostart_enabled()))
    items.append(pystray.MenuItem("Beenden", lambda: shutdown()))
    tray = pystray.Icon("GrabKeep", make_icon(64), "GrabKeep", pystray.Menu(*items))
    tray.run()
    return True


def set_password_interactive():
    import getpass
    first = getpass.getpass("Neues GrabKeep-Passwort (mind. 6 Zeichen): ")
    if len(first) < 6 or first != getpass.getpass("Passwort wiederholen: "):
        sys.exit("Zu kurz oder nicht identisch – nichts geändert.")
    config.update(pw=generate_password_hash(first), tokens=[])
    save_config()
    print("Passwort gespeichert.")


def main_server():
    if os.environ.get("GRABKEEP_PASSWORD"):
        if not config["pw"] or not check_password_hash(config["pw"], os.environ["GRABKEEP_PASSWORD"]):
            config.update(pw=generate_password_hash(os.environ["GRABKEEP_PASSWORD"]), tokens=[])
            save_config()
    if not config["pw"]:
        sys.exit("Kein Passwort gesetzt. Erst `python app.py --set-password` ausführen "
                 "oder GRABKEEP_PASSWORD setzen.")
    restore()
    for _ in range(WORKERS):
        threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=ensure_tools, daemon=True).start()
    if KEEP_HOURS > 0:
        threading.Thread(target=cleanup_loop, daemon=True).start()
    start_server()
    threading.Event().wait()


def main():
    if "--set-password" in sys.argv:
        return set_password_interactive()
    if SERVER:
        return main_server()
    quiet = "--tray" in sys.argv or "--no-browser" in sys.argv
    if already_running():
        if not quiet:
            webbrowser.open(LOCAL_URL)
        return
    restore()
    for _ in range(WORKERS):
        threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=ensure_tools, daemon=True).start()
    start_server()
    if not quiet:
        threading.Timer(0.8, lambda: webbrowser.open(LOCAL_URL)).start()
    if "--no-tray" in sys.argv or not run_tray():
        threading.Event().wait()


if __name__ == "__main__":
    main()
