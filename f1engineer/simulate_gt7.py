"""A pretend PlayStation running GT7, for testing without the game.

    python -m f1engineer.simulate_gt7 --lap-time 12 --seconds 80

It waits for the heartbeat like the real console does, then streams encrypted packets to
whoever sent it. Point the engineer at this PC:  python -m f1engineer --game gt7 --ps-ip 127.0.0.1
"""
from __future__ import annotations

import argparse
import math
import socket
import time

from .gt7 import HEARTBEAT_PORT, Frame, build_plain, encrypt


class FakeGt7:
    def __init__(self, lap_time: float = 12.0, total_laps: int = 0, fuel_per_lap: float = 6.0,
                 tank: float = 60.0, slow_down: bool = False, speed: float = 1.0) -> None:
        self.lap_time, self.total_laps = lap_time, total_laps
        self.fuel_per_lap, self.tank = fuel_per_lap, tank
        self.slow_down, self.speed = slow_down, speed
        self.t = 0.0                    # seconds of driving
        self.packet = 0
        self.laps_done = 0
        self.best = -1
        self.last = -1
        self.lap_len = lap_time
        self.fuel = tank
        self.tyre = 70.0

    def step(self, dt: float) -> Frame:
        self.t += dt
        self.packet += 1
        self.lap_len = self.lap_time + (0.5 * self.laps_done if self.slow_down else 0.0)
        in_lap = self.t - sum(self._lap_lengths())
        if in_lap >= self.lap_len:
            self.laps_done += 1
            self.last = int(round(self.lap_len * 1000 + (self.laps_done % 3) * 7))
            self.best = self.last if self.best < 0 else min(self.best, self.last)
            self.fuel = max(0.0, self.fuel - self.fuel_per_lap)
            in_lap = 0.0
        frac = in_lap / self.lap_len
        speed = 150 + 90 * math.sin(frac * 2 * math.pi * 3)
        self.tyre = min(118.0, 70 + 4.0 * self.laps_done + 10 * frac)
        return Frame(packet_id=self.packet, rpm=5000 + 2500 * math.sin(frac * 20), fuel=max(0.0, self.fuel - self.fuel_per_lap * frac),
                     fuel_capacity=self.tank, speed_kph=speed,
                     tyre_temp=(self.tyre + 3, self.tyre + 2, self.tyre, self.tyre - 1),
                     lap=self.laps_done + 1, total_laps=self.total_laps, best_ms=self.best, last_ms=self.last,
                     on_track=True, gear=4, throttle=0.6, brake=0.0, car_code=3213)

    def _lap_lengths(self) -> list:
        return [self.lap_time + (0.5 * i if self.slow_down else 0.0) for i in range(self.laps_done)]


def serve(host: str, hb_port: int, seconds: float, **kw) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, hb_port))
    sock.settimeout(0.05)
    sim = FakeGt7(**kw)
    peer = None
    start = time.monotonic()
    next_t = start
    dt = 1 / 60
    speed = sim.speed
    print(f"fake GT7 console waiting for a heartbeat on {host}:{sock.getsockname()[1]} ...", flush=True)
    while time.monotonic() - start < seconds:
        try:
            data, addr = sock.recvfrom(64)
            if data[:1] == b"A":
                if peer != addr:
                    print(f"heartbeat from {addr[0]}:{addr[1]}, streaming", flush=True)
                peer = addr
        except socket.timeout:
            pass
        now = time.monotonic()
        while peer and now >= next_t:
            sock.sendto(encrypt(build_plain(sim.step(dt * speed))), peer)
            next_t += dt
        if not peer:
            next_t = now
    sock.close()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="fake GT7 console for testing")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=HEARTBEAT_PORT, help="heartbeat port to listen on")
    p.add_argument("--seconds", type=float, default=80)
    p.add_argument("--lap-time", type=float, default=12.0)
    p.add_argument("--total-laps", type=int, default=0)
    p.add_argument("--fuel-per-lap", type=float, default=6.0)
    p.add_argument("--degrade", action="store_true", help="each lap half a second slower")
    p.add_argument("--speed", type=float, default=1.0, help="run the clock faster than real time")
    a = p.parse_args(argv)
    serve(a.host, a.port, a.seconds, lap_time=a.lap_time, total_laps=a.total_laps,
          fuel_per_lap=a.fuel_per_lap, slow_down=a.degrade, speed=a.speed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
