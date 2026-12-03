"""UDP socket loop: receive, validate, decode, count, dispatch."""
from __future__ import annotations

import errno
import logging
import socket
import threading
import time
from collections import Counter
from dataclasses import dataclass, field

from .dispatcher import PacketDispatcher
from .gaps import GapDetector
from .protocol import (
    PACKET_FORMAT, PacketId, ProtocolError, SizeMismatch, TruncatedPacket,
    UnknownPacketId, UnsupportedFormat, decode_packet,
)

log = logging.getLogger("f1engineer.receiver")

# Windows reports these with its own WSA numbers.
_ADDR_IN_USE = {errno.EADDRINUSE, 10048}
_ADDR_NOT_AVAILABLE = {errno.EADDRNOTAVAIL, 10049}
_ACCESS_DENIED = {errno.EACCES, 10013}


class ReceiverError(Exception):
    """Unrecoverable receiver problem, with a message fit to show the user."""


@dataclass
class ReceiverStats:
    packets: int = 0
    bytes: int = 0
    by_id: Counter = field(default_factory=Counter)
    malformed: int = 0           # wrong size / truncated
    unknown_id: int = 0
    unsupported_format: Counter = field(default_factory=Counter)
    decode_errors: int = 0
    filtered: int = 0            # from a source other than --source-ip
    est_missed: Counter = field(default_factory=Counter)
    socket_errors: int = 0
    last_rx: float | None = None


def _explain_bind_error(exc: OSError, ip: str, port: int) -> str:
    code = exc.errno
    if isinstance(exc, socket.gaierror):
        return f"'{ip}' is not a valid IPv4 address or hostname."
    if code in _ADDR_IN_USE:
        return (f"UDP port {port} is already in use. Close other telemetry tools "
                f"(SimHub, other F1 apps, another copy of this program) or pick a "
                f"different port with --port (and set the same port in the game).")
    if code in _ADDR_NOT_AVAILABLE:
        return (f"{ip} is not an address on this PC. Use --bind 0.0.0.0 (all "
                f"interfaces) or one of this PC's own IPs.")
    if code in _ACCESS_DENIED:
        return (f"Permission denied for UDP port {port}. On Windows this usually "
                f"means another program has the port exclusively; try another --port.")
    return f"Could not bind {ip}:{port}: {exc}"


class TelemetryReceiver:
    RECV_BUFSIZE = 2048  # largest F1 25 datagram is 1460 bytes

    def __init__(
        self,
        bind_ip: str = "0.0.0.0",
        port: int = 20777,
        dispatcher: PacketDispatcher | None = None,
        *,
        source_ip: str | None = None,
        recv_timeout: float = 0.5,
        rcvbuf_bytes: int = 4 * 1024 * 1024,
        idle_warn_s: float = 5.0,
        stats_interval_s: float = 10.0,
        max_consecutive_errors: int = 20,
    ) -> None:
        self.bind_ip = bind_ip
        self.port = port
        self.dispatcher = dispatcher or PacketDispatcher()
        self.stats = ReceiverStats()
        self.gaps = GapDetector()
        self.ready = threading.Event()  # set once the socket is bound
        self._source_ip = source_ip
        self._timeout = recv_timeout
        self._rcvbuf = rcvbuf_bytes
        self._idle_warn_s = idle_warn_s
        self._stats_interval = stats_interval_s
        self._max_errors = max_consecutive_errors
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._consecutive_errors = 0
        self._last_source: tuple[str, int] | None = None
        self._warn_state: dict[str, tuple[int, float]] = {}
        self._idle_warned = False
        self._started = 0.0
        self._next_idle_warn = 0.0
        self._last_stats_time = 0.0
        self._last_stats_packets = 0

    # ---- lifecycle -------------------------------------------------------
    def stop(self) -> None:
        """Ask run() to exit; safe to call from a signal handler or thread."""
        self._stop.set()

    def run(self) -> None:
        """Receive until stop() is called. Raises ReceiverError on fatal problems."""
        sock = self._open_socket()
        self._sock = sock
        now = time.monotonic()
        self._started = self._last_stats_time = now
        self._next_idle_warn = now + self._idle_warn_s
        self.ready.set()
        log.info("Listening for F1 25 telemetry (format %d) on UDP %s:%d",
                 PACKET_FORMAT, self.bind_ip, self.port)
        try:
            while not self._stop.is_set():
                try:
                    data, addr = sock.recvfrom(self.RECV_BUFSIZE)
                except socket.timeout:
                    self._housekeeping()
                    continue
                except ConnectionResetError:
                    continue  # Windows can raise this on UDP; harmless
                except OSError as exc:
                    if self._stop.is_set():
                        break
                    self._on_socket_error(exc)
                    continue
                self._consecutive_errors = 0
                self._handle_datagram(data, addr)
                self._housekeeping()
        finally:
            sock.close()
            self._sock = None
            self._log_summary()

    # ---- socket ----------------------------------------------------------
    def _open_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self._rcvbuf)
            except OSError as exc:
                log.debug("could not enlarge receive buffer: %s", exc)
            sock.bind((self.bind_ip, self.port))
            sock.settimeout(self._timeout)
        except OSError as exc:
            sock.close()
            raise ReceiverError(_explain_bind_error(exc, self.bind_ip, self.port)) from exc
        self.port = sock.getsockname()[1]  # resolves port 0 for tests
        log.debug("receive buffer: %d bytes",
                  sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF))
        return sock

    def _on_socket_error(self, exc: OSError) -> None:
        self.stats.socket_errors += 1
        self._consecutive_errors += 1
        log.warning("socket error while receiving: %s", exc)
        if self._consecutive_errors >= self._max_errors:
            raise ReceiverError(
                f"{self._consecutive_errors} socket errors in a row; giving up. "
                f"Last error: {exc}") from exc
        time.sleep(min(0.05 * self._consecutive_errors, 1.0))

    # ---- datagram handling ----------------------------------------------
    def _handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        stats = self.stats
        if self._source_ip and addr[0] != self._source_ip:
            stats.filtered += 1
            self._warn_limited("filtered", f"ignoring packets from {addr[0]} "
                               f"(only accepting {self._source_ip})")
            return
        now = time.monotonic()
        stats.packets += 1
        stats.bytes += len(data)
        stats.last_rx = now
        if self._idle_warned:
            log.info("telemetry is flowing again")
            self._idle_warned = False
        self._next_idle_warn = now + self._idle_warn_s
        if addr != self._last_source:
            if self._last_source is None:
                log.info("receiving from %s:%d", *addr)
            else:
                log.warning("packet source changed to %s:%d", *addr)
            self._last_source = addr

        try:
            packet = decode_packet(data)
        except UnsupportedFormat as exc:
            stats.unsupported_format[exc.packet_format] += 1
            self._warn_limited(f"fmt{exc.packet_format}", self._format_advice(exc))
            return
        except UnknownPacketId as exc:
            stats.unknown_id += 1
            self._warn_limited("unknown_id", f"ignoring unknown packet id {exc.packet_id}")
            return
        except (SizeMismatch, TruncatedPacket) as exc:
            stats.malformed += 1
            self._warn_limited("malformed", f"dropping malformed packet: {exc}")
            return
        except Exception:  # noqa: BLE001 - never let one bad datagram stop us
            stats.decode_errors += 1
            if stats.decode_errors <= 3:
                log.exception("unexpected error decoding a %d-byte packet", len(data))
            return

        stats.by_id[packet.packet_id] += 1
        missed = self.gaps.observe(packet.header)
        if missed:
            stats.est_missed[packet.packet_id] += missed
            self._warn_limited(
                f"gap{int(packet.packet_id)}",
                f"~{missed} {packet.packet_id.name} packet(s) appear to have been lost")
        self.dispatcher.dispatch(packet)

    @staticmethod
    def _format_advice(exc: UnsupportedFormat) -> str:
        fmt = exc.packet_format
        if fmt == 2026:
            return ("receiving packet format 2026 (the 'F1 25: 2026 Season Pack' UDP "
                    "mode). This build only decodes format 2025. In the game's UDP "
                    "settings choose the F1 25 / '2025' UDP format.")
        return (f"receiving packet format {fmt}, but this build only decodes {PACKET_FORMAT}. "
                f"In the game's UDP settings set UDP Format to {PACKET_FORMAT}.")

    # ---- reporting -------------------------------------------------------
    def _warn_limited(self, key: str, message: str) -> None:
        """Log the first 3 occurrences, then at most once every 10 seconds."""
        count, last = self._warn_state.get(key, (0, 0.0))
        now = time.monotonic()
        count += 1
        if count <= 3 or now - last >= 10.0:
            suffix = f" (x{count} so far)" if count > 3 else ""
            log.warning("%s%s", message, suffix)
            last = now
        self._warn_state[key] = (count, last)

    def _housekeeping(self) -> None:
        now = time.monotonic()
        if now >= self._next_idle_warn:
            ref = self.stats.last_rx if self.stats.last_rx is not None else self._started
            log.warning(
                "no telemetry for %.0fs on UDP port %d. Is the game in a session "
                "(not in a menu)? Check: UDP Telemetry On, UDP IP = this PC, port, "
                "UDP Format 2025, Windows firewall.", now - ref, self.port)
            self._idle_warned = True
            self._next_idle_warn = now + 30.0
        if now - self._last_stats_time >= self._stats_interval:
            self._log_stats(now)

    def _log_stats(self, now: float) -> None:
        s = self.stats
        elapsed = now - self._last_stats_time
        rate = (s.packets - self._last_stats_packets) / elapsed if elapsed > 0 else 0.0
        self._last_stats_time, self._last_stats_packets = now, s.packets
        if s.packets == 0:
            return
        counts = " ".join(f"{pid.name.lower()}={n}" for pid, n in sorted(s.by_id.items()))
        log.info("stats: %d pkts (%.0f/s) | %s | malformed=%d wrong_format=%d est_lost=%d",
                 s.packets, rate, counts or "(none decoded)", s.malformed,
                 sum(s.unsupported_format.values()), sum(s.est_missed.values()))

    def _log_summary(self) -> None:
        s = self.stats
        log.info("stopped. total: %d packets, %d bytes, %d malformed, %d unsupported-format, "
                 "~%d estimated lost, %d socket errors, %d handler errors",
                 s.packets, s.bytes, s.malformed, sum(s.unsupported_format.values()),
                 sum(s.est_missed.values()), s.socket_errors, self.dispatcher.handler_errors)
