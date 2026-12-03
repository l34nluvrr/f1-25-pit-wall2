"""F1 25 Pit Wall, hosted: one website, many drivers.   python -m f1engineer.hosted

  PS5 --UDP--> uploader on the driver's PC --HTTPS--> this server --> the driver's browser

The server speaks only HTTP (hosts put HTTPS in front of it) and needs only the Python standard
library. Every signed-in driver gets a private Rig (tracker + engineer + radio) fed by their own
upload key; nobody can see anybody else's data.

Settings (environment variables, or the matching flags):
  PITWALL_SECRET       required. 16+ random characters. Keep it the same across restarts.
  PORT / --port        port to listen on (hosts set PORT for you; default 8080)
  PITWALL_SITE_URL     public address, e.g. https://f1-25-pit-wall.onrender.com (shown to the uploader)
  PITWALL_TRUST_PROXY  1 when behind a host's HTTPS proxy (uses X-Forwarded-For/Proto)
  PITWALL_MAX_RIGS     most drivers streaming at once (default 40); more get "server full"
  PITWALL_IDLE_MIN     forget a driver's live session after this many idle minutes (default 20)
  PITWALL_BLOCKED      comma-separated account ids to refuse
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import secrets
import struct
import sys
import threading
import time
import zipfile
import zlib
from collections import defaultdict, deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__
from .accounts import Account, AccountAuthority
from .rig import Rig

log = logging.getLogger("f1engineer.hosted")

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
COOKIE = "pitwall"
MAX_BODY = 512 * 1024              # compressed upload
MAX_RAW = 2 * 1024 * 1024          # after decompression
MAX_FRAMES = 600
MAX_FRAME = 2048
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class RateLimiter:
    """Allow `limit` events per `window` seconds for each key (in memory)."""

    def __init__(self, limit: int, window: float, clock=time.monotonic) -> None:
        self.limit, self.window, self._clock = limit, window, clock
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self._clock()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            if len(self._hits) > 5000:                      # keep the table small
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] > self.window]:
                    del self._hits[k]
            return True


class RigHub:
    """The live sessions, one per driver, capped and forgotten when idle."""

    def __init__(self, max_rigs: int = 40, idle_s: float = 1200.0, clock=time.monotonic) -> None:
        self.max_rigs, self.idle_s, self._clock = max_rigs, idle_s, clock
        self._rigs: dict[str, Rig] = {}
        self._lock = threading.Lock()
        self.idle = Rig()                                   # shown to people with no stream yet; never fed

    def get(self, acct_id: str) -> Rig | None:
        return self._rigs.get(acct_id)

    def get_or_create(self, acct_id: str) -> Rig | None:
        with self._lock:
            rig = self._rigs.get(acct_id)
            if rig is None:
                self.sweep_locked()
                if len(self._rigs) >= self.max_rigs:
                    return None
                rig = self._rigs[acct_id] = Rig()
            return rig

    def sweep_locked(self) -> int:
        now = self._clock()
        gone = [k for k, r in self._rigs.items() if now - r.last_seen > self.idle_s]
        for k in gone:
            self._rigs.pop(k).close()
        return len(gone)

    def sweep(self) -> int:
        with self._lock:
            return self.sweep_locked()

    def __len__(self) -> int:
        return len(self._rigs)


def parse_frames(body: bytes) -> list[bytes]:
    """Inverse of the uploader's pack(): zlib, then [u16 length][bytes]... Raises ValueError."""
    d = zlib.decompressobj()
    try:
        raw = d.decompress(body, MAX_RAW)
    except zlib.error as exc:
        raise ValueError("not compressed data") from exc
    if d.unconsumed_tail:
        raise ValueError("upload too large")
    frames, i = [], 0
    while i < len(raw):
        if i + 2 > len(raw):
            raise ValueError("truncated upload")
        (n,) = struct.unpack_from("<H", raw, i)
        i += 2
        if n > MAX_FRAME or i + n > len(raw) or len(frames) >= MAX_FRAMES:
            raise ValueError("bad frame")
        frames.append(raw[i:i + n])
        i += n
    return frames


START_BAT = r"""@echo off
title F1 25 Pit Wall uploader
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 pitwall_uploader.py
  goto done
)
where python >nul 2>nul
if %errorlevel%==0 (
  python pitwall_uploader.py
  goto done
)
echo Python is not installed.
echo Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then run this again.
:done
echo.
pause
"""

README_TXT = """F1 25 PIT WALL - UPLOADER  (for {name})

1. Keep this folder together. Double-click start.bat. A black window opens and stays open.
2. In F1 25 on the PS5:  Settings > Telemetry Settings
     UDP Telemetry: On      UDP Broadcast Mode: Off
     UDP IP Address: this PC's IP address (the window tells you if packets arrive)
     UDP Port: 20777        UDP Send Rate: 20 Hz is plenty      UDP Format: 2025
3. Open {site} in your browser and drive. The page lights up when data arrives.

This folder contains YOUR private upload key (in config.json). Do not share it.
Closing the black window stops the upload.
"""


def build_uploader_zip(site: str, upload_key: str, name: str) -> bytes:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploader.py"), "rb") as fh:
        script = fh.read()
    cfg = json.dumps({"site": site, "key": upload_key, "port": 20777}, indent=2)
    stamp = (2026, 1, 1, 0, 0, 0)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for fname, data in (("pitwall_uploader.py", script),
                            ("config.json", cfg.encode()),
                            ("start.bat", START_BAT.replace("\n", "\r\n").encode()),
                            ("READ ME.txt", README_TXT.format(name=name, site=site).replace("\n", "\r\n").encode())):
            info = zipfile.ZipInfo("f1-25-pit-wall-uploader/" + fname, stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    return buf.getvalue()


class PitWallServer:
    def __init__(self, secret: str, host: str = "0.0.0.0", port: int = 8080, site_url: str = "",
                 trust_proxy: bool = False, max_rigs: int = 40, idle_min: float = 20.0,
                 blocked=()) -> None:
        self.auth = AccountAuthority(secret, set(blocked))
        self.hub = RigHub(max_rigs, idle_min * 60)
        self.host, self.port = host, port
        self.site_url = site_url.rstrip("/")
        self.trust_proxy = trust_proxy
        self.signups_ip = RateLimiter(8, 3600)
        self.signups_all = RateLimiter(300, 3600)
        self.logins = RateLimiter(20, 600)
        self.ingest_rate = RateLimiter(12, 1.0)             # per driver, per second
        self._httpd: ThreadingHTTPServer | None = None
        self._stop = threading.Event()

    # ---- life cycle ------------------------------------------------------
    def start(self) -> None:
        self._httpd = ThreadingHTTPServer((self.host, self.port), self._handler())
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, name="http", daemon=True).start()
        threading.Thread(target=self._janitor, name="janitor", daemon=True).start()

    def _janitor(self) -> None:
        while not self._stop.wait(60):
            n = self.hub.sweep()
            if n:
                log.info("forgot %d idle session(s); %d live", n, len(self.hub))

    def stop(self) -> None:
        self._stop.set()
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()

    # ---- the handler -----------------------------------------------------
    def _handler(self):
        app = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "PitWall"
            timeout = 30

            def log_message(self, fmt, *args):
                log.debug("%s - %s", self.address_string(), fmt % args)

            # -- helpers
            def client_ip(self) -> str:
                if app.trust_proxy:
                    fwd = self.headers.get("X-Forwarded-For", "")
                    if fwd:
                        return fwd.split(",")[-1].strip()      # the entry our own proxy added
                return self.client_address[0]

            def https(self) -> bool:
                return app.trust_proxy and self.headers.get("X-Forwarded-Proto", "") == "https"

            def send(self, code: int, body: bytes, ctype: str, extra: dict | None = None,
                     cookies: list[str] | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Frame-Options", "DENY")
                if code >= 400:                      # the request body may be unread: never reuse this connection
                    self.send_header("Connection", "close")
                    self.close_connection = True
                if ctype.startswith("text/html"):
                    self.send_header("Content-Security-Policy", CSP)
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                for c in cookies or []:
                    self.send_header("Set-Cookie", c)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def json(self, code: int, payload: dict, cookies: list[str] | None = None) -> None:
                self.send(code, json.dumps(payload).encode(), "application/json; charset=utf-8",
                          cookies=cookies)

            def page(self, name: str) -> None:
                try:
                    with open(os.path.join(WEB_DIR, name), "rb") as fh:
                        self.send(200, fh.read(), "text/html; charset=utf-8")
                except OSError:
                    self.send(500, b"page missing", "text/plain")

            def cookie_key(self) -> str:
                try:
                    return SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE).value  # type: ignore[union-attr]
                except (AttributeError, Exception):  # noqa: BLE001
                    return ""

            def me(self) -> Account | None:
                return app.auth.login(self.cookie_key())

            def set_cookie(self, key: str, clear: bool = False) -> str:
                flags = "Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if self.https() else "")
                return f"{COOKIE}={'' if clear else key}; {flags}; Max-Age={0 if clear else 31536000}"

            def site(self) -> str:
                if app.site_url:
                    return app.site_url
                proto = "https" if self.https() else "http"
                return f"{proto}://{self.headers.get('Host', 'localhost')}"

            def read_json(self, limit: int = 4096) -> dict | None:
                if "application/json" not in self.headers.get("Content-Type", ""):
                    self.json(415, {"error": "send JSON"})
                    return None
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    if n > limit:
                        raise ValueError
                    data = json.loads(self.rfile.read(n) or b"{}")
                    if not isinstance(data, dict):
                        raise ValueError
                    return data
                except (ValueError, UnicodeDecodeError):
                    self.json(400, {"error": "bad request"})
                    return None

            # -- GET
            def do_HEAD(self):  # noqa: N802
                self.do_GET()

            def do_GET(self):  # noqa: N802
                url = urlparse(self.path)
                path, acct = url.path, None
                if path == "/healthz":
                    return self.send(200, b"ok", "text/plain")
                if path in ("/", "/index.html"):
                    return self.page("index.html" if self.me() else "site.html")
                if path == "/setup":
                    if not self.me():
                        return self.send(302, b"", "text/plain", {"Location": "/"})
                    return self.page("setup.html")
                acct = self.me()
                if path.startswith("/api/") and acct is None:
                    return self.json(401, {"error": "sign in"})
                if path == "/api/me":
                    return self.json(200, {"name": acct.name, "version": __version__,
                                           "hosted": True})
                if path in ("/api/state", "/api/map", "/api/standings"):
                    rig = app.hub.get(acct.id) or app.hub.idle
                    rig.touch() if rig is not app.hub.idle else None
                    try:
                        if path == "/api/map":
                            return self.json(200, rig.map())
                        if path == "/api/standings":
                            return self.json(200, rig.standings())
                        try:
                            since = int(parse_qs(url.query).get("since", ["0"])[0])
                        except ValueError:
                            since = 0
                        return self.json(200, rig.state(since))
                    except Exception:  # noqa: BLE001
                        log.exception("building state failed")
                        return self.json(500, {"error": "state failed"})
                if path == "/api/account":
                    return self.json(200, {"name": acct.name, "key": self.cookie_key()})
                if path == "/api/uploader.zip":
                    ukey = app.auth.upload_key_for(self.cookie_key())
                    data = build_uploader_zip(self.site(), ukey or "", acct.name)
                    return self.send(200, data, "application/zip",
                                     {"Content-Disposition": 'attachment; filename="f1-25-pit-wall-uploader.zip"'})
                self.send(404, b"not found", "text/plain")

            # -- POST
            def do_POST(self):  # noqa: N802
                path = urlparse(self.path).path
                if path == "/api/ingest":
                    return self.ingest()
                if path == "/api/signup":
                    ip = self.client_ip()
                    if not (app.signups_ip.allow(ip) and app.signups_all.allow("all")):
                        return self.json(429, {"error": "too many sign-ups, try again later"})
                    body = self.read_json()
                    if body is None:
                        return
                    try:
                        acct, login_key, _ = app.auth.create(str(body.get("name", "")))
                    except ValueError as exc:
                        return self.json(400, {"error": str(exc)})
                    return self.json(200, {"name": acct.name, "key": login_key},
                                     cookies=[self.set_cookie(login_key)])
                if path == "/api/login":
                    if not app.logins.allow(self.client_ip()):
                        return self.json(429, {"error": "too many tries, wait a few minutes"})
                    body = self.read_json(1024)
                    if body is None:
                        return
                    key = str(body.get("key", "")).strip()
                    acct = app.auth.login(key)
                    if acct is None:
                        return self.json(401, {"error": "that key is not valid"})
                    return self.json(200, {"name": acct.name}, cookies=[self.set_cookie(key)])
                if path == "/api/logout":
                    return self.json(200, {"ok": True}, cookies=[self.set_cookie("", clear=True)])
                if path == "/api/ask":
                    acct = self.me()
                    if acct is None:
                        return self.json(401, {"error": "sign in"})
                    body = self.read_json()
                    if body is None:
                        return
                    q = str(body.get("q", "")).strip()
                    if not q:
                        return self.json(400, {"error": "empty question"})
                    rig = app.hub.get(acct.id)
                    if rig is None:
                        return self.json(200, {"answer": "I have no telemetry from you yet. Start the uploader and a session."})
                    return self.json(200, {"answer": rig.ask(q[:300])})
                self.send(404, b"not found", "text/plain")

            def ingest(self) -> None:
                acct = app.auth.ingest(self.headers.get("X-Pitwall-Key", ""))
                if acct is None:
                    return self.json(401, {"error": "bad key"})
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    n = -1
                if not 0 < n <= MAX_BODY:
                    return self.json(413, {"error": "bad size"})
                body = self.rfile.read(n)
                if not app.ingest_rate.allow(acct.id):
                    return self.json(429, {"error": "slow down"})
                try:
                    frames = parse_frames(body)
                except ValueError as exc:
                    return self.json(400, {"error": str(exc)})
                rig = app.hub.get_or_create(acct.id)
                if rig is None:
                    return self.json(503, {"error": "server full, try again later"})
                ok, bad = rig.feed_datagrams(frames)
                self.json(200, {"ok": True, "accepted": ok, "rejected": bad})

        return H


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m f1engineer.hosted",
                                description="F1 25 Pit Wall website (many drivers).")
    p.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    p.add_argument("--dev", action="store_true", help="local testing: a throwaway secret is used")
    p.add_argument("--debug", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S", stream=sys.stdout)
    secret = os.environ.get("PITWALL_SECRET", "")
    if not secret:
        if not args.dev:
            print("PITWALL_SECRET is not set. Make one with:  python -c \"import secrets;print(secrets.token_urlsafe(32))\"\n"
                  "and set it as an environment variable on your host (keep it; changing it signs everyone out).")
            return 2
        secret = secrets.token_urlsafe(32)
        log.warning("--dev: using a throwaway secret, every key stops working when this program stops")
    env = os.environ.get
    srv = PitWallServer(secret, args.host, args.port, env("PITWALL_SITE_URL", ""),
                        env("PITWALL_TRUST_PROXY", "") in ("1", "true", "yes"),
                        int(env("PITWALL_MAX_RIGS", "40")), float(env("PITWALL_IDLE_MIN", "20")),
                        [b.strip() for b in env("PITWALL_BLOCKED", "").split(",") if b.strip()])
    try:
        srv.start()
    except OSError as exc:
        log.error("cannot listen on %s:%s (%s)", args.host, args.port, exc)
        return 2
    log.info("F1 25 Pit Wall %s listening on %s:%d", __version__, args.host, srv.port)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    srv.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
