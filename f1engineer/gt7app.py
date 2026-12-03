"""`python -m f1engineer --game gt7 --ps-ip <PlayStation IP>`: the GT7 engineer and its page."""
from __future__ import annotations

import json
import logging
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .gt7 import HEARTBEAT_PORT, TELEMETRY_PORT, Gt7Client, Gt7Tracker

log = logging.getLogger("gt7")
PAGE = Path(__file__).parent / "web" / "gt7.html"


class Gt7Server:
    def __init__(self, tracker: Gt7Tracker, host: str = "127.0.0.1", port: int = 8080) -> None:
        self.tracker = tracker
        tracker_ref = tracker

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):             # noqa: D401 - keep the console clean
                pass

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):                       # noqa: N802
                path = self.path.split("?")[0]
                if path == "/api/state":
                    self._send(200, json.dumps(tracker_ref.snapshot()).encode(), "application/json")
                elif path in ("/", "/index.html"):
                    self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
                else:
                    self._send(404, b"not found", "text/plain")

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.port = self.httpd.server_address[1]
        self.host = host

    @property
    def url(self) -> str:
        return f"http://localhost:{self.port}"

    def start(self) -> None:
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="gt7-web").start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def run_gt7(args) -> int:
    from .__main__ import guess_lan_ips
    tracker = Gt7Tracker()
    if not args.quiet:
        tracker.subscribe(lambda m: print(f"ENGINEER  {m.text}", flush=True))

    speaker = worker = None
    if args.speak:
        from .tts import ROUTINE, SpeechError, SpeechWorker, Speaker, voice_command
        try:
            worker = SpeechWorker(voice_command(args.speak_voice, args.speak_rate, args.speak_volume))
        except SpeechError as exc:
            log.error("speech output: %s", exc)
            return 2
        speaker = Speaker(worker, on_status=lambda s: print(s, flush=True))
        tracker.subscribe(lambda m: speaker.say(m.text, ROUTINE))

        def _start() -> None:
            try:
                name = worker.open()
            except SpeechError as exc:
                log.error("speech output could not start: %s (text still prints)", exc)
                return
            speaker.start()
            log.info("speech on (voice: %s)", name)
        threading.Thread(target=_start, daemon=True, name="speaker-start").start()

    try:
        server = Gt7Server(tracker, "0.0.0.0" if args.dashboard_lan else "127.0.0.1", args.dashboard_port)
    except OSError as exc:
        log.error("could not open the page on port %s: %s", args.dashboard_port, exc)
        return 2
    server.start()
    log.info("GT7 page: open %s in your browser", server.url)
    if args.dashboard_lan:
        from .__main__ import guess_lan_ips as ips
        for ip in ips():
            log.info("on your Wi-Fi (phone/tablet): http://%s:%d", ip, server.port)
    if args.open_dashboard:
        webbrowser.open(server.url)

    try:
        client = Gt7Client(args.ps_ip, tracker.handle, telemetry_port=args.gt7_port,
                           heartbeat_port=args.gt7_heartbeat_port)
    except OSError as exc:
        log.error("could not listen on UDP %s: %s (is another telemetry program running?)", args.gt7_port, exc)
        server.stop()
        return 2
    log.info("asking the PlayStation at %s for GT7 telemetry. Start a race or a time trial.", args.ps_ip)
    try:
        client.run()
    except KeyboardInterrupt:
        pass
    finally:
        client.stop()
        server.stop()
        if speaker:
            speaker.stop()
        if worker:
            worker.close()
    return 0
