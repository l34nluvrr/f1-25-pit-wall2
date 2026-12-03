"""Gran Turismo 7 telemetry: decrypt, decode, track laps and fuel, and talk like an engineer.

GT7 sends one UDP packet per frame (about 60 a second) to whoever sends it a "heartbeat".
The packets are encrypted with Salsa20. The layout below comes from the community
documentation of the game's motion-rig output (MacManley/gt7-udp, MIT licence; originally
reverse-engineered by Bornhall). It has not yet been checked against a real console.

GT7 only describes YOUR car. There is no live race position and no other cars, so there is no
gap ladder here. What the engineer can honestly talk about is laps, fuel, tyre temperature and pace.
"""
from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

log = logging.getLogger("gt7")

HEARTBEAT_PORT = 33739      # we send "A" to the console here
TELEMETRY_PORT = 33740      # the console sends packets back to us here
PACKET_A_LEN = 296
MAGIC = 0x47375330          # "0S7G" read as little-endian
KEY = b"Simulator Interface Packet GT7 ver 0.0"[:32]
IV_XOR_A = 0xDEADBEAF

# ----------------------------------------------------------------------------- Salsa20

_M = 0xFFFFFFFF


def _rotl(v: int, n: int) -> int:
    return ((v << n) & _M) | (v >> (32 - n))


def _salsa_block(key: bytes, nonce: bytes, counter: int) -> bytes:
    k = struct.unpack("<8I", key)
    n = struct.unpack("<2I", nonce)
    c = (counter & _M, counter >> 32)
    s = (0x61707865, k[0], k[1], k[2], k[3], 0x3320646E, n[0], n[1],
         c[0], c[1], 0x79622D32, k[4], k[5], k[6], k[7], 0x6B206574)
    x = list(s)

    def qr(a: int, b: int, c_: int, d: int) -> None:
        x[b] ^= _rotl((x[a] + x[d]) & _M, 7)
        x[c_] ^= _rotl((x[b] + x[a]) & _M, 9)
        x[d] ^= _rotl((x[c_] + x[b]) & _M, 13)
        x[a] ^= _rotl((x[d] + x[c_]) & _M, 18)

    for _ in range(10):
        qr(0, 4, 8, 12); qr(5, 9, 13, 1); qr(10, 14, 2, 6); qr(15, 3, 7, 11)     # columns
        qr(0, 1, 2, 3); qr(5, 6, 7, 4); qr(10, 11, 8, 9); qr(15, 12, 13, 14)     # rows
    return struct.pack("<16I", *[(x[i] + s[i]) & _M for i in range(16)])


def salsa20_xor(data: bytes, key: bytes, nonce: bytes) -> bytes:
    """Encrypt or decrypt (the same operation) with a 32-byte key and 8-byte nonce."""
    out = bytearray(len(data))
    for block, pos in enumerate(range(0, len(data), 64)):
        stream = _salsa_block(key, nonce, block)
        chunk = data[pos:pos + 64]
        for i, b in enumerate(chunk):
            out[pos + i] = b ^ stream[i]
    return bytes(out)


def _nonce(iv1: int) -> bytes:
    return struct.pack("<II", (iv1 ^ IV_XOR_A) & _M, iv1 & _M)


def decrypt(datagram: bytes) -> bytes | None:
    """Return the plain packet, or None if it is not a GT7 'A' packet."""
    if len(datagram) != PACKET_A_LEN:
        return None
    iv1 = struct.unpack_from("<I", datagram, 0x40)[0]
    plain = salsa20_xor(datagram, KEY, _nonce(iv1))
    if struct.unpack_from("<I", plain, 0)[0] != MAGIC:
        return None
    return plain


def encrypt(plain: bytes) -> bytes:
    """Used by the simulator: the IV sits in the clear at 0x40, so keep it and encrypt."""
    iv1 = struct.unpack_from("<I", plain, 0x40)[0]
    out = bytearray(salsa20_xor(plain, KEY, _nonce(iv1)))
    out[0x40:0x44] = plain[0x40:0x44]       # the console sends the IV in the clear
    return bytes(out)


# ----------------------------------------------------------------------------- packet

@dataclass
class Frame:
    packet_id: int = 0
    rpm: float = 0.0
    fuel: float = 0.0               # litres
    fuel_capacity: float = 0.0
    speed_kph: float = 0.0
    tyre_temp: tuple = (0.0, 0.0, 0.0, 0.0)      # FL FR RL RR, deg C
    lap: int = 0                    # laps completed + current, as the game counts it
    total_laps: int = 0             # 0 when the event has no lap limit
    best_ms: int = -1
    last_ms: int = -1
    start_pos: int = -1             # grid slot before the start, -1 afterwards
    cars: int = -1
    on_track: bool = False
    paused: bool = False
    loading: bool = False
    gear: int = 0
    throttle: float = 0.0           # 0..1
    brake: float = 0.0
    car_code: int = 0


def parse(plain: bytes) -> Frame:
    u = struct.unpack_from
    flags = u("<h", plain, 142)[0]
    gears = plain[144]
    return Frame(
        packet_id=u("<i", plain, 112)[0],
        rpm=u("<f", plain, 60)[0],
        fuel=u("<f", plain, 68)[0], fuel_capacity=u("<f", plain, 72)[0],
        speed_kph=u("<f", plain, 76)[0] * 3.6,
        tyre_temp=u("<4f", plain, 96),
        lap=u("<h", plain, 116)[0], total_laps=u("<h", plain, 118)[0],
        best_ms=u("<i", plain, 120)[0], last_ms=u("<i", plain, 124)[0],
        start_pos=u("<h", plain, 132)[0], cars=u("<h", plain, 134)[0],
        on_track=bool(flags & 1), paused=bool(flags & 2), loading=bool(flags & 4),
        gear=gears & 0x0F, throttle=plain[145] / 255.0, brake=plain[146] / 255.0,
        car_code=u("<i", plain, 296 - 4)[0],
    )


def build_plain(frame: Frame, iv1: int = 0x1234ABCD) -> bytes:
    """Make a plain 'A' packet from a Frame (simulator and tests)."""
    b = bytearray(PACKET_A_LEN)
    p = struct.pack_into
    p("<I", b, 0, MAGIC)
    p("<f", b, 60, frame.rpm)
    p("<I", b, 64, iv1)
    p("<f", b, 68, frame.fuel); p("<f", b, 72, frame.fuel_capacity)
    p("<f", b, 76, frame.speed_kph / 3.6)
    p("<4f", b, 96, *frame.tyre_temp)
    p("<i", b, 112, frame.packet_id)
    p("<h", b, 116, frame.lap); p("<h", b, 118, frame.total_laps)
    p("<i", b, 120, frame.best_ms); p("<i", b, 124, frame.last_ms)
    p("<h", b, 132, frame.start_pos); p("<h", b, 134, frame.cars)
    flags = (1 if frame.on_track else 0) | (2 if frame.paused else 0) | (4 if frame.loading else 0)
    p("<h", b, 142, flags)
    b[144] = frame.gear & 0x0F
    b[145] = int(max(0.0, min(1.0, frame.throttle)) * 255)
    b[146] = int(max(0.0, min(1.0, frame.brake)) * 255)
    p("<i", b, 292, frame.car_code)
    return bytes(b)


# ----------------------------------------------------------------------------- tracker

def lap_text(ms: int) -> str:
    if ms is None or ms <= 0:
        return "no time"
    m, rest = divmod(ms, 60000)
    return f"{m}:{rest / 1000:06.3f}"


def spoken_lap(ms: int) -> str:
    m, rest = divmod(ms, 60000)
    s = rest / 1000
    return f"{m} minute{'s' if m != 1 else ''} {s:.1f}" if m else f"{s:.1f} seconds"


@dataclass
class Message:
    kind: str       # lap, best, fuel, tyres, pace, race
    text: str


@dataclass
class Gt7Tracker:
    """Follows laps, fuel and tyre temperature and produces short engineer messages."""
    clock: Callable[[], float] = time.monotonic
    hot_c: float = 105.0                # tyres above this are 'running hot'
    cold_c: float = 60.0
    frame: Frame | None = None
    laps: list = field(default_factory=list)        # [(lap_number, ms)]
    best_ms: int = -1
    fuel_per_lap: float | None = None
    messages: list = field(default_factory=list)
    _subs: list = field(default_factory=list)
    _last_lap_seen: int | None = None
    _last_ms_seen: int = -1
    _pending: tuple | None = None       # (lap_just_finished, deadline)
    _fuel_at_lap_start: float | None = None
    _fuel_hist: deque = field(default_factory=lambda: deque(maxlen=5))
    _hot: bool = False
    _cold: bool = False
    _fuel_called: int | None = None
    _last_packet: float = 0.0
    packets: int = 0

    def subscribe(self, fn: Callable[[Message], None]) -> None:
        self._subs.append(fn)

    def _say(self, kind: str, text: str) -> None:
        m = Message(kind, text)
        self.messages.append(m)
        del self.messages[:-100]
        for fn in list(self._subs):
            try:
                fn(m)
            except Exception:                                   # noqa: BLE001 - never break the feed
                log.exception("subscriber failed")

    # -- state
    @property
    def connected(self) -> bool:
        return self.packets > 0 and self.clock() - self._last_packet < 3.0

    def laps_of_fuel(self) -> float | None:
        if self.frame and self.fuel_per_lap and self.fuel_per_lap > 0:
            return max(0.0, self.frame.fuel) / self.fuel_per_lap
        return None

    def reset(self) -> None:
        self.laps.clear(); self.best_ms = -1; self.fuel_per_lap = None
        self._fuel_hist.clear(); self._last_lap_seen = None; self._last_ms_seen = -1
        self._pending = None; self._fuel_at_lap_start = None
        self._hot = self._cold = False; self._fuel_called = None

    # -- feed
    def handle(self, f: Frame) -> None:
        now = self.clock()
        self._last_packet = now
        self.packets += 1
        prev = self.frame
        self.frame = f
        if f.loading or (not f.on_track and f.lap <= 0 and f.last_ms <= 0):
            return                                              # menus, loading, replay
        if prev and f.lap < prev.lap:                           # restarted the session
            self.reset()
        if self._last_lap_seen is None:
            self._last_lap_seen = f.lap
            self._last_ms_seen = f.last_ms
            self._fuel_at_lap_start = f.fuel
        if f.lap > self._last_lap_seen:
            self._pending = (self._last_lap_seen, now + 1.0)
            self._last_lap_seen = f.lap
        if self._pending:
            lap_done, deadline = self._pending
            changed = f.last_ms > 0 and f.last_ms != self._last_ms_seen
            if changed or (now >= deadline and f.last_ms > 0):
                self._pending = None
                self._lap_done(lap_done, f)
            elif now >= deadline:
                self._pending = None
        self._tyres(f)

    def _lap_done(self, lap: int, f: Frame) -> None:
        ms = f.last_ms
        self._last_ms_seen = ms
        self.laps.append((lap, ms))
        prev_best = self.best_ms
        if self.best_ms < 0 or ms < self.best_ms:
            self.best_ms = ms
        if f.best_ms > 0 and (self.best_ms < 0 or f.best_ms < self.best_ms):
            self.best_ms = f.best_ms
        # fuel burned over that lap (a refuel shows as a rise, so ignore that lap)
        if self._fuel_at_lap_start is not None and f.fuel_capacity > 0:
            used = self._fuel_at_lap_start - f.fuel
            if 0.05 < used < f.fuel_capacity:
                self._fuel_hist.append(used)
                self.fuel_per_lap = sum(self._fuel_hist) / len(self._fuel_hist)
        self._fuel_at_lap_start = f.fuel

        if prev_best > 0 and ms < prev_best:
            self._say("best", f"Lap {lap}, {spoken_lap(ms)}. Personal best, by {(prev_best - ms) / 1000:.1f}.")
        elif prev_best > 0:
            self._say("lap", f"Lap {lap}, {spoken_lap(ms)}. Plus {(ms - prev_best) / 1000:.1f} to your best.")
        else:
            self._say("lap", f"Lap {lap}, {spoken_lap(ms)}.")
        self._pace(ms)
        self._fuel(f)
        if f.total_laps > 0:
            left = f.total_laps - lap
            if left == 1:
                self._say("race", "Last lap. Bring it home.")
            elif left > 1 and left in (2, 5, 10):
                self._say("race", f"{left} laps to go.")

    def _pace(self, ms: int) -> None:
        recent = [m for _, m in self.laps[-4:]]
        if len(recent) == 4 and self.best_ms > 0:
            if all(b > a for a, b in zip(recent, recent[1:])) and recent[-1] - self.best_ms > 1500:
                self._say("pace", f"Your last three laps have each been slower. You are {(recent[-1] - self.best_ms) / 1000:.1f} off your best. Check the tyres.")

    def _fuel(self, f: Frame) -> None:
        left = self.laps_of_fuel()
        if left is None or f.fuel_capacity <= 0:
            return
        whole = int(left)
        bucket = whole if whole <= 3 else None
        if bucket is not None and self._fuel_called != bucket:
            self._fuel_called = bucket
            if whole <= 0:
                self._say("fuel", "Fuel is critical. Less than a lap in the tank.")
            else:
                self._say("fuel", f"Fuel: about {whole} lap{'s' if whole != 1 else ''} left at this rate.")
        elif bucket is None:
            self._fuel_called = None

    def _tyres(self, f: Frame) -> None:
        temps = [t for t in f.tyre_temp if t > 0]
        if len(temps) < 4 or not f.on_track:
            return
        hottest = max(temps)
        if hottest > self.hot_c and not self._hot:
            self._hot = True
            self._say("tyres", f"Tyres are running hot, {hottest:.0f} degrees. Ease off them a little.")
        elif hottest < self.hot_c - 8:
            self._hot = False
        if f.speed_kph > 60 and hottest < self.cold_c and not self._cold:
            self._cold = True
            self._say("tyres", "Tyres are still cold. Take care on the way in.")
        elif hottest > self.cold_c + 8:
            self._cold = False

    # -- view for the page
    def snapshot(self) -> dict:
        f = self.frame or Frame()
        left = self.laps_of_fuel()
        last = self.laps[-1][1] if self.laps else -1
        return {
            "connected": self.connected, "packets": self.packets, "on_track": f.on_track, "paused": f.paused,
            "speed_kph": round(f.speed_kph), "rpm": round(f.rpm), "gear": f.gear,
            "throttle": round(f.throttle, 2), "brake": round(f.brake, 2),
            "lap": f.lap, "total_laps": f.total_laps,
            "last_ms": last, "best_ms": self.best_ms,
            "fuel": round(f.fuel, 1), "fuel_capacity": round(f.fuel_capacity, 1),
            "fuel_per_lap": round(self.fuel_per_lap, 2) if self.fuel_per_lap else None,
            "fuel_laps_left": round(left, 1) if left is not None else None,
            "tyres": [round(t) for t in f.tyre_temp],
            "laps": [{"lap": n, "ms": m} for n, m in self.laps[-12:]],
            "messages": [{"kind": m.kind, "text": m.text} for m in self.messages[-30:]],
        }


# ----------------------------------------------------------------------------- network

class Gt7Client:
    """Sends the heartbeat and receives packets. Runs until stop()."""

    def __init__(self, console_ip: str, on_frame: Callable[[Frame], None],
                 bind_ip: str = "0.0.0.0", telemetry_port: int = TELEMETRY_PORT,
                 heartbeat_port: int = HEARTBEAT_PORT, heartbeat_s: float = 2.0) -> None:
        self.console = (console_ip, heartbeat_port)
        self.on_frame = on_frame
        self.heartbeat_s = heartbeat_s
        self.bad = 0
        self._stop = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((bind_ip, telemetry_port))
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        last_beat = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now - last_beat >= self.heartbeat_s:
                last_beat = now
                try:
                    self.sock.sendto(b"A", self.console)
                except OSError as exc:
                    log.warning("could not send heartbeat to %s:%d (%s)", *self.console, exc)
            try:
                data, _ = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            plain = decrypt(data)
            if plain is None:
                self.bad += 1
                if self.bad in (1, 50):
                    log.warning("received a packet that is not a GT7 'A' packet (%d bytes)", len(data))
                continue
            self.on_frame(parse(plain))
        self.sock.close()
