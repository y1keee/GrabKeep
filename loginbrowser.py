"""Anmelden im Browser auf dem Server.

Die Oberfläche zeigt laufend Bilder eines Chromium, das hier läuft, und schickt
Klicks und Tasten zurück. So meldet man sich auf der echten Seite an, und die
Cookies bleiben gleich dort, wo GrabKeep sie braucht. Der Browser startet nur
fürs Anmelden, mit leerem Profil, und wird danach samt Profil verworfen.
Eingaben werden nirgends gespeichert oder protokolliert.
"""

import importlib.util
import os
import queue
import threading
import time
from pathlib import Path

import logins

MAX_TIME = 15 * 60
IDLE_TIME = 45        # so lange ohne Zuschauer, dann Schluss
KEYS = {"Enter", "Backspace", "Tab", "Delete", "Escape", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"}


def _executable():
    return os.environ.get("GRABKEEP_CHROMIUM") or None


def available():
    if importlib.util.find_spec("playwright") is None:
        return False
    if _executable():
        return True
    folder = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    return bool(folder and any(Path(folder).glob("chromium*")))


class Session:
    def __init__(self, key, width, height, touch, on_done):
        self.key, self.touch, self.on_done = key, bool(touch), on_done
        self.width = max(320, min(1100, int(width)))
        self.height = max(420, min(900, int(height)))
        self.status, self.error = "start", None     # start, open, done, error, closed
        self.frame, self.seq = b"", 0
        self.seen = time.time()
        self.todo = queue.Queue(maxsize=200)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    @property
    def active(self):
        return self.status in ("start", "open")

    def public(self):
        info = logins.site_info(self.key)
        return {"site": self.key, "label": info["label"], "auto": bool(info["session"]), "status": self.status,
                "error": self.error, "seq": self.seq, "width": self.width, "height": self.height}

    def send(self, event):
        try:
            self.todo.put_nowait(event)
        except queue.Full:
            pass

    # Ab hier alles in einem Thread, Playwright verträgt keinen Wechsel.

    def _run(self):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=_executable())
                try:
                    self._drive(browser)
                finally:
                    browser.close()
        except Exception as exc:
            # Nur die Art des Fehlers: Texte von Playwright könnten Eingaben enthalten.
            print("Anmelde-Browser:", type(exc).__name__)
            if self.active:
                self.status, self.error = "error", "Der Browser auf dem Server ist abgebrochen. Bitte noch einmal versuchen."
        finally:
            self.frame = b""
            if self.active:
                self.status = "closed"

    def _drive(self, browser):
        with_ua = browser.new_page()
        agent = with_ua.evaluate("navigator.userAgent").replace("HeadlessChrome", "Chrome")
        with_ua.close()
        ctx = browser.new_context(viewport={"width": self.width, "height": self.height}, user_agent=agent,
                                  locale="de-DE", timezone_id=os.environ.get("TZ") or "Europe/Berlin",
                                  device_scale_factor=1.5, accept_downloads=False)
        ctx.set_default_timeout(5000)
        page = ctx.new_page()
        try:
            page.goto(logins.site_info(self.key)["url"], wait_until="commit", timeout=30000)
        except Exception:
            self.status, self.error = "error", "Die Anmeldeseite ist nicht erreichbar."
            return
        self.status = "open"
        self.seen = started = time.time()
        shot = check = 0
        while self.status == "open":
            now = time.time()
            if now - started > MAX_TIME or now - self.seen > IDLE_TIME:
                self.status, self.error = "closed", "Die Anmeldung wurde wegen Untätigkeit geschlossen."
                return
            pages = [p for p in ctx.pages if not p.is_closed()]
            if not pages:
                self.status = "closed"
                return
            page = pages[-1]    # manche Seiten öffnen fürs Anmelden ein eigenes Fenster
            try:
                event = self.todo.get(timeout=0.05)
            except queue.Empty:
                event = None
            if event:
                self._apply(page, ctx, event)
                shot = min(shot, now - 0.25)
            if now - shot > 0.4 and self.todo.empty():
                shot = now
                try:
                    self.frame = page.screenshot(type="jpeg", quality=70, timeout=4000)
                    self.seq += 1
                except Exception:
                    page.wait_for_timeout(200)
            if now - check > 1.5 and logins.site_info(self.key)["session"]:
                check = now
                self._finish(ctx, quiet=True)
            page.wait_for_timeout(20)   # lässt Playwright seine Ereignisse abarbeiten

    def _apply(self, page, ctx, event):
        kind = event.get("type")
        try:
            if kind == "click":
                x, y = float(event["x"]), float(event["y"])
                if 0 <= x <= self.width and 0 <= y <= self.height:
                    page.mouse.click(x, y)
            elif kind == "text":
                page.keyboard.type(str(event.get("text") or "")[:500], delay=15)
            elif kind == "key" and event.get("key") in KEYS:
                page.keyboard.press(event["key"])
            elif kind == "scroll":
                page.mouse.wheel(0, max(-1500, min(1500, float(event.get("dy") or 0))))
            elif kind == "drag":     # Schieberätsel
                pts = [(float(a), float(b)) for a, b in event.get("points") or []][:200]
                if len(pts) > 1:
                    page.mouse.move(*pts[0])
                    page.mouse.down()
                    for p in pts[1:]:
                        page.mouse.move(*p)
                        page.wait_for_timeout(12)
                    page.mouse.up()
            elif kind == "back":
                page.go_back(wait_until="commit")
            elif kind == "finish":
                self._finish(ctx, quiet=False)
        except Exception as exc:
            print("Anmelde-Browser, Eingabe:", type(exc).__name__)

    def _finish(self, ctx, quiet):
        cookies = [{"domain": c["domain"].lower(), "path": c["path"], "name": c["name"], "value": c["value"],
                    "secure": c["secure"], "httponly": c["httpOnly"], "expires": max(0, int(c["expires"]))}
                   for c in ctx.cookies()]
        if quiet and not logins.logged_in(logins.pick(cookies, self.key), self.key):
            return
        try:
            self.on_done(self.key, cookies)
            self.status, self.error = "done", None
        except ValueError as exc:
            self.error = str(exc)


_lock = threading.Lock()
_current = None


def current():
    return _current


def start(key, width, height, touch, on_done):
    global _current
    with _lock:
        stop()
        _current = Session(key, width, height, touch, on_done)
        return _current


def stop():
    if _current and _current.active:
        _current.status = "closed"
        _current.thread.join(8)
