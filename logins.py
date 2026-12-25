"""Anmeldungen: Cookies je Seite, damit GrabKeep Videos laden kann, die eine
Seite nur angemeldet zeigt.

Jede Anmeldung liegt als eigene Datei in <Daten>/logins und ist so viel wert
wie ein Passwort. Sie geht nur an yt-dlp und wird über die Oberfläche nie
wieder ausgegeben.
"""

import http.cookiejar
import io
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path

# hosts: Adressen der Links, cookies: Domains, deren Cookies gebraucht werden,
# session: ohne diese Cookies ist niemand angemeldet.
SITES = {
    "tiktok": {"label": "TikTok", "hosts": ["tiktok.com"], "cookies": ["tiktok.com"],
               "session": ["sessionid"], "url": "https://www.tiktok.com/login/qrcode"},
    "instagram": {"label": "Instagram", "hosts": ["instagram.com"], "cookies": ["instagram.com"],
                  "session": ["sessionid"], "url": "https://www.instagram.com/accounts/login/"},
    "youtube": {"label": "YouTube", "hosts": ["youtube.com", "youtu.be"], "cookies": ["youtube.com"],
                "session": ["LOGIN_INFO"],
                "url": "https://accounts.google.com/ServiceLogin?service=youtube&continue=https%3A%2F%2Fwww.youtube.com%2F"},
    "x": {"label": "X (Twitter)", "hosts": ["x.com", "twitter.com", "t.co"], "cookies": ["x.com", "twitter.com"],
          "session": ["auth_token"], "url": "https://x.com/i/flow/login"},
    "facebook": {"label": "Facebook", "hosts": ["facebook.com", "fb.watch"], "cookies": ["facebook.com"],
                 "session": ["c_user", "xs"], "url": "https://www.facebook.com/login"},
    "reddit": {"label": "Reddit", "hosts": ["reddit.com", "redd.it"], "cookies": ["reddit.com"],
               "session": ["reddit_session"], "url": "https://www.reddit.com/login"},
}
SECOND_LEVEL = {"ac", "co", "com", "gov", "net", "org"}
DOMAIN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")
MAX_COOKIES = 500


def in_domain(host, domain):
    return host == domain or host.endswith("." + domain)


def site_key(url):
    """Zu welcher Anmeldung gehört ein Link? Unbekannte Seiten heißen wie ihre Domain."""
    try:
        host = (urllib.parse.urlsplit(str(url).strip()).hostname or "").lower()
    except ValueError:
        return None
    for key, site in SITES.items():
        if any(in_domain(host, h) for h in site["hosts"]):
            return key
    if not DOMAIN.match(host):
        return None   # IP-Adressen und Unfug
    parts = host.split(".")
    n = 3 if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in SECOND_LEVEL else 2
    return ".".join(parts[-n:])


def valid_site(key):
    return isinstance(key, str) and (key in SITES or site_key("https://" + key) == key)


def site_info(key):
    return SITES.get(key) or {"label": key, "hosts": [key], "cookies": [key], "session": [], "url": f"https://{key}/"}


NEEDS_LOGIN = re.compile(
    r"--cookies|sign in|log ?in\b|log into|login (is )?required|requiring login|registered users|members-only|"
    r"not a bot|empty media response|confirm your age", re.I)


def needs_login(message):
    """Könnte es mit einer Anmeldung klappen? Private YouTube-Videos zum Beispiel nicht."""
    text = str(message or "")
    return bool(NEEDS_LOGIN.search(text)) and not re.search(r"private video|\bdrm\b", text, re.I)


# ---------------------------------------------------------------- Cookies lesen

def _clean(value):
    return isinstance(value, str) and not re.search(r"[\x00-\x1f\x7f]", value)


def parse(text):
    """Liest eine cookies.txt (Netscape-Format) oder einen JSON-Export."""
    text = str(text or "").lstrip("\ufeff").strip()
    found = []
    if text[:1] in "[{" and text:
        try:
            data = json.loads(text)
        except ValueError:
            raise ValueError("Die Datei ist kein lesbarer Cookie-Export.") from None
        data = data.get("cookies") if isinstance(data, dict) else data
        for c in data if isinstance(data, list) else []:
            if isinstance(c, dict):
                found.append({"domain": c.get("domain"), "path": c.get("path") or "/", "name": c.get("name"),
                              "value": c.get("value"), "secure": bool(c.get("secure")),
                              "httponly": bool(c.get("httpOnly")),
                              "expires": c.get("expirationDate") or c.get("expires") or 0})
    else:
        for line in text.splitlines():
            httponly = line.startswith("#HttpOnly_")
            line = line[10:] if httponly else line
            cols = line.split("\t")
            if line.startswith("#") or len(cols) != 7:
                continue
            found.append({"domain": cols[0], "path": cols[2], "secure": cols[3].upper() == "TRUE",
                          "expires": cols[4], "name": cols[5], "value": cols[6], "httponly": httponly})
    out = []
    for c in found:
        try:
            c["expires"] = max(0, int(float(c["expires"] or 0)))
        except (TypeError, ValueError, OverflowError):
            c["expires"] = 0
        if all(_clean(c[k]) for k in ("domain", "path", "name", "value")) and c["name"] and c["domain"]:
            c["domain"] = c["domain"].lower()
            out.append(c)
    return out


def pick(cookies, key):
    """Nur Cookies dieser Seite, nichts Abgelaufenes. Alles andere wird nie gespeichert."""
    now = time.time()
    domains = site_info(key)["cookies"]
    return [c for c in cookies if any(in_domain(c["domain"].lstrip("."), d) for d in domains)
            and not 0 < c["expires"] < now][:MAX_COOKIES]


def logged_in(cookies, key):
    names = {c["name"] for c in cookies if c["value"]}
    need = site_info(key)["session"]
    return all(n in names for n in need) if need else bool(names)


def to_text(cookies):
    lines = ["# Netscape HTTP Cookie File", ""]
    for c in cookies:
        lines.append(("#HttpOnly_" if c["httponly"] else "") + "\t".join([
            c["domain"], "TRUE" if c["domain"].startswith(".") else "FALSE", c["path"],
            "TRUE" if c["secure"] else "FALSE", str(c["expires"]), c["name"], c["value"]]))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- Ablage

class Store:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        os.chmod(self.folder, 0o700)
        self.lock = threading.RLock()
        self.rev = 0
        try:
            index = json.loads((self.folder / "index.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            index = {}
        self.index = {k: v for k, v in index.items() if valid_site(k) and isinstance(v, dict) and self._file(k).exists()}

    def _file(self, key):
        if not valid_site(key):
            raise ValueError("Unbekannte Seite.")
        return self.folder / f"{key}.txt"

    def _write(self, path, text):
        tmp = path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # von Anfang an nur für GrabKeep lesbar
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)

    def _save_index(self):
        self.rev += 1
        self._write(self.folder / "index.json", json.dumps(self.index, ensure_ascii=False, indent=1))

    def has(self, key):
        return key in self.index

    def save(self, key, cookies, device=None):
        cookies = pick(cookies, key)
        label = site_info(key)["label"]
        if not cookies:
            raise ValueError(f"Darin sind keine gültigen Cookies von {label}.")
        if not logged_in(cookies, key):
            raise ValueError(f"Darin steckt keine Anmeldung bei {label}. Erst dort anmelden, dann noch einmal.")
        need = site_info(key)["session"]
        ends = [c["expires"] for c in cookies if c["name"] in need and c["expires"]]
        with self.lock:
            self._write(self._file(key), to_text(cookies))
            self.index[key] = {"saved": time.time(), "device": device, "expires": min(ends, default=None),
                               "rejected": False}
            self._save_index()

    def delete(self, key):
        with self.lock:
            self._file(key).unlink(missing_ok=True)
            if self.index.pop(key, None) is not None:
                self._save_index()

    def open(self, key):
        """Kopie für einen Download: (Textstrom für yt-dlp, Stand der Anmeldung)."""
        with self.lock:
            if key not in self.index:
                return None, None
            return io.StringIO(self._file(key).read_text(encoding="utf-8")), self.index[key]["saved"]

    def report(self, key, stamp, ok, jar=None):
        """Nach einem Download mit Anmeldung. Manche Seiten tauschen Cookies
        unterwegs aus; die neuen müssen behalten werden, sonst endet die Anmeldung."""
        with self.lock:
            entry = self.index.get(key)
            if not entry or entry["saved"] != stamp:
                return   # inzwischen gelöscht oder neu angemeldet
            if ok and jar is not None:
                fresh = pick(from_jar(jar), key)
                if logged_in(fresh, key):
                    self._write(self._file(key), to_text(fresh))
            if entry.get("rejected") == ok:
                entry["rejected"] = not ok
                self._save_index()


def from_jar(jar):
    out = []
    for c in jar:
        if isinstance(c, http.cookiejar.Cookie) and _clean(c.value or "") and _clean(c.name):
            out.append({"domain": c.domain.lower(), "path": c.path, "name": c.name, "value": c.value or "",
                        "secure": bool(c.secure), "expires": int(c.expires or 0),
                        "httponly": bool(c.has_nonstandard_attr("HTTPOnly") or c.has_nonstandard_attr("HttpOnly"))})
    return out
