"""F1 25 Pit Wall uploader: forwards your PS5's telemetry to the website.

Standalone on purpose (Python standard library only, imports nothing else from this project),
so the website can hand it to friends as one small file.

  PS5  --UDP-->  this program (on your PC)  --HTTPS-->  the Pit Wall website

Run it with the config.json from the website's zip next to it (start.bat does that):
    {"site": "https://your-site.example", "key": "<your upload key>", "port": 20777}

Only F1 25 packets (format 2025) are forwarded. The busy packet types (motion, lap data, car
telemetry, car status) are thinned to 8 per second, because the page only redraws a few times a
second; everything else (events, session info, participants...) is sent untouched. Batches are
compressed, so a race is a few KB/s.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import queue
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import zlib

PACKET_FORMAT = 2025
THROTTLED = {0, 2, 6, 7}          # motion, lap data, car telemetry, car status
THROTTLE_S = 0.125                # 8 per second
BATCH_S = 0.25
MAX_FRAME = 2048
MAX_QUEUE = 4000
VERSION = "1"


def guess_lan_ips() -> list[str]:
    """Best-effort guess of this PC's LAN address (sends no traffic)."""
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


class Thinner:
    """Keeps only the newest datagram of each busy type per THROTTLE_S; passes the rest."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._last_sent: dict[int, float] = {}
        self._pending: dict[int, bytes] = {}

    def offer(self, data: bytes) -> list[bytes]:
        """Returns the datagrams to send now (maybe none)."""
        if len(data) < 29 or len(data) > MAX_FRAME * 2:
            return []
        fmt = struct.unpack_from("<H", data, 0)[0]
        if fmt != PACKET_FORMAT:
            return []
        pid = data[6]
        if pid not in THROTTLED:
            return [data]
        now = self._clock()
        if now - self._last_sent.get(pid, -1e9) >= THROTTLE_S:
            self._last_sent[pid] = now
            self._pending.pop(pid, None)
            return [data]
        self._pending[pid] = data           # newest wins; flushed by flush()
        return []

    def flush(self) -> list[bytes]:
        """Datagrams that were held back and whose slot has now opened."""
        now, out = self._clock(), []
        for pid in list(self._pending):
            if now - self._last_sent.get(pid, -1e9) >= THROTTLE_S:
                self._last_sent[pid] = now
                out.append(self._pending.pop(pid))
        return out


def pack(frames: list[bytes]) -> bytes:
    """[u16 length][bytes] repeated, then zlib-compressed."""
    raw = b"".join(struct.pack("<H", len(f)) + f for f in frames)
    return zlib.compress(raw, 6)


class Poster:
    """Sends batches over one kept-alive connection (a new HTTPS handshake 4 times a second is wasteful)."""

    def __init__(self, site: str, key: str, timeout: float = 8.0) -> None:
        u = urllib.parse.urlparse(site)
        self.https, self.host, self.port = u.scheme == "https", u.hostname or "", u.port
        self.key, self.timeout = key, timeout
        self._conn: http.client.HTTPConnection | None = None

    def _connect(self) -> http.client.HTTPConnection:
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        return cls(self.host, self.port, timeout=self.timeout)

    def post(self, body: bytes) -> dict:
        """Raises urllib.error.HTTPError on a non-200 answer, OSError on network trouble."""
        headers = {"Content-Type": "application/x-pitwall", "X-Pitwall-Key": self.key,
                   "User-Agent": f"pitwall-uploader/{VERSION}"}
        for attempt in (1, 2):
            try:
                if self._conn is None:
                    self._conn = self._connect()
                self._conn.request("POST", "/api/ingest", body=body, headers=headers)
                resp = self._conn.getresponse()
                data = resp.read()
                break
            except (http.client.HTTPException, OSError):
                self.close()                      # a stale kept-alive connection: retry once on a fresh one
                if attempt == 2:
                    raise
        if resp.status != 200:
            self.close()
            raise urllib.error.HTTPError(self.host, resp.status, resp.reason, resp.headers, None)
        return json.loads(data or b"{}")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None


def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    site, key = str(cfg.get("site", "")).strip(), str(cfg.get("key", "")).strip()
    if not site.startswith(("https://", "http://")) or not key:
        raise ValueError("config.json needs a \"site\" (https://...) and a \"key\"")
    return {"site": site, "key": key, "port": int(cfg.get("port", 20777))}


def run(site: str, key: str, port: int, stop: threading.Event | None = None, out=None) -> int:
    out = out or (lambda s: print(s, flush=True))
    stop = stop or threading.Event()
    q: "queue.Queue[bytes]" = queue.Queue(maxsize=MAX_QUEUE)
    thin = Thinner()
    poster = Poster(site, key)
    stats = {"seen": 0, "dropped_fmt": 0, "sent": 0, "errors": 0, "last_err": "", "ok_at": 0.0}

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("0.0.0.0", port))
    except OSError as exc:
        out(f"Could not listen on UDP port {port}: {exc}\nIs another copy (or the old Pit Wall program) running?")
        return 2
    sock.settimeout(0.2)

    def receive() -> None:
        while not stop.is_set():
            try:
                data, _ = sock.recvfrom(4096)
            except socket.timeout:
                for d in thin.flush():
                    _put(d)
                continue
            except OSError:
                return
            stats["seen"] += 1
            sent = thin.offer(data)
            if not sent and len(data) >= 29 and struct.unpack_from("<H", data, 0)[0] != PACKET_FORMAT:
                stats["dropped_fmt"] += 1
            for d in sent + thin.flush():
                _put(d)

    def _put(d: bytes) -> None:
        try:
            q.put_nowait(d)
        except queue.Full:
            try:
                q.get_nowait()          # drop the oldest rather than the newest
                q.put_nowait(d)
            except (queue.Empty, queue.Full):
                pass

    threading.Thread(target=receive, name="udp-in", daemon=True).start()
    out(f"Listening for the PS5 on UDP port {port}. Sending to {site}")
    ips = guess_lan_ips()
    if ips:
        out("Enter this as the UDP IP address in F1 25:  " + "   or   ".join(ips))
    out("Leave this window open while you race. Press Ctrl+C to stop.")
    last_report, backoff, fatal = time.monotonic(), 0.0, False
    try:
        while not stop.is_set() and not fatal:
            time.sleep(BATCH_S)
            frames: list[bytes] = []
            while len(frames) < 400:
                try:
                    frames.append(q.get_nowait())
                except queue.Empty:
                    break
            if frames:
                try:
                    poster.post(pack(frames))
                    stats["sent"] += len(frames)
                    stats["ok_at"], backoff = time.monotonic(), 0.0
                except urllib.error.HTTPError as exc:
                    if exc.code in (401, 403):
                        out("The website rejected your key. Download a fresh uploader from the site.")
                        fatal = True
                    stats["errors"] += 1
                    stats["last_err"] = f"HTTP {exc.code}"
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    stats["errors"] += 1
                    stats["last_err"] = str(getattr(exc, "reason", exc))
                    backoff = min(10.0, backoff * 2 or 1.0)      # the site may be waking up (~1 min)
                    time.sleep(backoff)
            if time.monotonic() - last_report >= 5:
                last_report = time.monotonic()
                if stats["seen"] == 0:
                    out("No data from the PS5 yet. Check the UDP IP/port in F1 25 Telemetry Settings.")
                else:
                    state = "OK" if time.monotonic() - stats["ok_at"] < 10 else f"trouble ({stats['last_err'] or 'waiting'})"
                    extra = f", {stats['dropped_fmt']} ignored (not F1 25)" if stats["dropped_fmt"] else ""
                    out(f"PS5 packets seen {stats['seen']}, sent {stats['sent']}{extra}. Site: {state}")
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        poster.close()
        sock.close()
    return 1 if fatal else 0


def main(argv: list[str] | None = None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Forward F1 25 telemetry to the Pit Wall website")
    ap.add_argument("--config", default=os.path.join(here, "config.json"))
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        print(f"Cannot read {args.config}: {exc}")
        return 2
    return run(cfg["site"], cfg["key"], cfg["port"])


if __name__ == "__main__":
    sys.exit(main())
