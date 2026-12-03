"""Synthetic F1 25 packets, and a fake "game" that sends them over UDP.

Use it to test the receiver and your network/firewall WITHOUT the console:

    python -m f1engineer.simulate --host 127.0.0.1 --port 20777

The tests also use these builders. NOTE: these packets are built from the same
layouts as the decoder, so they prove the plumbing and the arithmetic, not that
the layouts match the real game; only real data from your PS5 proves that.
"""
from __future__ import annotations

import argparse
import math
import random
import socket
import struct
import time

from . import protocol as P
from .protocol import MAX_CARS, PacketId

NAMES = ["VERSTAPPEN", "NORRIS", "LECLERC", "PIASTRI", "RUSSELL", "HAMILTON",
         "SAINZ", "ALONSO", "GASLY", "ALBON", "OCON", "HULKENBERG",
         "STROLL", "TSUNODA", "BORTOLETO", "ANTONELLI", "HADJAR", "BEARMAN",
         "LAWSON", "COLAPINTO"]


def header(packet_id: int, *, frame: int = 0, session_time: float = 0.0,
           session_uid: int = 0xF125F125, player: int = 0, secondary: int = 255,
           packet_format: int = 2025, game_year: int = 25) -> bytes:
    return P.HEADER_STRUCT.pack(packet_format, game_year, 1, 20, 1, packet_id,
                                session_uid, session_time, frame, frame, player, secondary)


def _pad(data: bytes, packet_id: PacketId) -> bytes:
    return data + bytes(P.EXPECTED_SIZE[packet_id] - len(data))


def blank(packet_id: PacketId, **hdr) -> bytes:
    """Valid header + zeroed body of the right size (for undecoded packet types)."""
    return _pad(header(packet_id, **hdr), packet_id)


def car_telemetry(t: float = 0.0, num_cars: int = 20, *,
                  car0: tuple[int, float, float] | None = None, **hdr) -> bytes:
    """`car0` = (speed_kph, throttle 0..1, brake 0..1) forces car 0's values."""
    out = bytearray(header(PacketId.CAR_TELEMETRY, session_time=t, **hdr))
    me = hdr.get("player", 0)
    for i in range(MAX_CARS):
        if i >= num_cars:
            out += bytes(P.CAR_TELEMETRY_STRUCT.size)
            continue
        speed = int(180 + 120 * math.sin(t * 0.6 + i))
        throttle = max(0.0, math.sin(t * 0.6 + i))
        brake = max(0.0, -math.sin(t * 0.6 + i))
        drs = 1 if speed > 280 else 0
        if i == me and car0 is not None:
            speed, throttle, brake = int(car0[0]), car0[1], car0[2]
            drs = 0
        gear = max(1, min(8, speed // 40))
        out += P.CAR_TELEMETRY_STRUCT.pack(
            speed, throttle, 0.05 * math.sin(t), brake,
            0, gear, 6000 + speed * 25, drs, 50, 0,
            300, 310, 320, 330, 95, 96, 91, 92, 102, 103, 98, 99, 105,
            23.1, 23.2, 25.0, 25.1, 0, 0, 0, 0)
    out += struct.pack("<BBb", 255, 255, 0)
    return bytes(out)


def car_status(t: float = 0.0, *, drs_allowed: int = 0, drs_distance: int = 0,
               fia_flag: int = 0, per_car: dict[int, tuple[int, int]] | None = None,
               fuel: float = 38.5, visual: int | None = None, **hdr) -> bytes:
    """`per_car` maps a car index to its own (drs_allowed, drs_activation_distance);
    every other car gets `drs_allowed` / `drs_distance`."""
    out = bytearray(header(PacketId.CAR_STATUS, session_time=t, **hdr))
    for i in range(MAX_CARS):
        allowed, act = (per_car or {}).get(i, (drs_allowed, drs_distance))
        out += P.CAR_STATUS_STRUCT.pack(
            1, 1, 1, 56, 0, fuel, 110.0, 12.3, 13000, 4000, 8, allowed, act,
            16 + (i + 2) % 3, visual if visual is not None else 16 + (i + 1) % 3, 4 + (i * 3) % 9, fia_flag, 250000.0, 120000.0, 2_310_000.0, 1, 0.0, 0.0, 0.0, 0)
    return bytes(out)


def car_damage(t: float = 0.0, *, tyre_wear: tuple[float, float, float, float] = (12.0, 13.0, 10.0, 11.0),
               **hdr) -> bytes:
    """`tyre_wear` is in the game's wheel order: RL, RR, FL, FR."""
    out = bytearray(header(PacketId.CAR_DAMAGE, session_time=t, **hdr))
    for _ in range(MAX_CARS):
        out += P.CAR_DAMAGE_STRUCT.pack(
            *tyre_wear, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    return bytes(out)


def lap_data(t: float = 0.0, num_cars: int = 20, *, lap_distance: float | None = None,
             lap: int | None = None, pit_status: int = 0, penalties: int = 0,
             warnings: int = 0, sector_starts: tuple[float, float] = (1900.0, 3900.0),
             gap_behind_ms: int = 0, deltas_ms: dict[int, int] | None = None,
             leader_ms: dict[int, int] | None = None, stagger_m: float = 0.0,
             last_lap_ms: int = 84_500, **hdr) -> bytes:
    """`stagger_m` spreads the cars along the track: car i is (i - you) * stagger_m metres behind you.
    `gap_behind_ms` is car 1's "gap to the car in front" (car 1 runs P2, right behind car 0).
    `deltas_ms` / `leader_ms` set any car's gap to the car in front / to the leader (car index -> ms)."""
    me = hdr.get("player", 0)
    deltas = {me + 1: gap_behind_ms, **(deltas_ms or {})}
    leader, acc = {}, 0
    for k in range(MAX_CARS):                    # car k runs P(k+1): gap to leader = running total
        acc += deltas.get(k, 0)
        leader[k] = acc
    leader.update(leader_ms or {})
    out = bytearray(header(PacketId.LAP_DATA, session_time=t, **hdr))
    lap = int(t // 85) + 1 if lap is None else lap
    dist = (t % 85) * 60.0 if lap_distance is None else lap_distance
    sector = 0 if dist < sector_starts[0] else 1 if dist < sector_starts[1] else 2
    for i in range(MAX_CARS):
        if i >= num_cars:
            out += bytes(P.LAP_DATA_STRUCT.size)
            continue
        out += P.LAP_DATA_STRUCT.pack(
            last_lap_ms, int((t % 85) * 1000), 28_100, 0, 0, 0, deltas.get(i, 0), 0, leader.get(i, 0), 0,
            (dist + (me - i) * stagger_m) % SIM_TRACK_LENGTH if stagger_m else dist, t * 60.0, 0.0,
            i + 1, lap, pit_status if i == me else 0, 0, sector, 0, penalties if i == me else 0,
            warnings if i == me else 0, 0, 0, 0, i + 1, 4, 2, 0, 0, 0, 0, 310.0, 255)
    out += struct.pack("<BB", 255, 255)
    return bytes(out)


SIM_TRACK_LENGTH = 5793
SIM_SECTOR_STARTS = (1900.0, 3900.0)
SIM_MARSHAL_ZONES = 21
SIM_STAGGER_M = 45.0                  # the fake field is spread out by this much per place
SIM_DRS_ZONE = (4300.0, 5000.0)       # the fake circuit's DRS zone, on its main straight (lap distance)


def sim_drs_per_car(dist: float, player: int, stagger_m: float = SIM_STAGGER_M,
                    num_cars: int = 20) -> dict[int, tuple[int, int]]:
    """DRS for the fake field: every second car (never you) has DRS while it is inside the zone."""
    out = {}
    for i in range(num_cars):
        d = (dist + (player - i) * stagger_m) % SIM_TRACK_LENGTH
        inside = SIM_DRS_ZONE[0] <= d <= SIM_DRS_ZONE[1]
        out[i] = (1 if inside and i != player and i % 2 else 0, 0)
    return out


def _build_sim_track(samples: int = 2400) -> tuple[list[float], list[tuple[float, float]]]:
    """A closed, lumpy circuit of exactly SIM_TRACK_LENGTH metres, away from the origin."""
    raw = []
    for k in range(samples):
        a = 2 * math.pi * k / samples
        raw.append((900 * math.cos(a) + 170 * math.cos(3 * a), 430 * math.sin(a) + 130 * math.sin(2 * a)))
    cum, total = [0.0], 0.0
    for k in range(samples):
        x0, z0 = raw[k]
        x1, z1 = raw[(k + 1) % samples]
        total += math.hypot(x1 - x0, z1 - z0)
        cum.append(total)
    scale = SIM_TRACK_LENGTH / total
    return [c * scale for c in cum], [(-420 + x * scale, 315 + z * scale) for x, z in raw]


_SIM_CUM, _SIM_PTS = _build_sim_track()


def sim_track_xz(dist: float) -> tuple[float, float, float]:
    """World (x, z) and heading (radians) at a lap distance on the fake circuit."""
    d = dist % SIM_TRACK_LENGTH
    lo, hi = 0, len(_SIM_PTS)
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if _SIM_CUM[mid] <= d:
            lo = mid
        else:
            hi = mid
    n = len(_SIM_PTS)
    (x0, z0), (x1, z1) = _SIM_PTS[lo], _SIM_PTS[(lo + 1) % n]
    seg = max(1e-9, _SIM_CUM[lo + 1] - _SIM_CUM[lo])
    f = (d - _SIM_CUM[lo]) / seg
    return x0 + (x1 - x0) * f, z0 + (z1 - z0) * f, math.atan2(x1 - x0, z1 - z0)


def motion(t: float = 0.0, num_cars: int = 20, *, dist: float = 0.0, stagger_m: float = 0.0,
           speed_ms: float = 60.0, **hdr) -> bytes:
    """Motion packet: each car sits on the fake circuit at its own lap distance.
    Cars run slightly different lines (a few metres either side), like real traffic."""
    me = hdr.get("player", 0)
    out = bytearray(header(PacketId.MOTION, session_time=t, **hdr))
    for i in range(MAX_CARS):
        if i >= num_cars:
            out += bytes(P.CAR_MOTION_STRUCT.size)
            continue
        d = (dist + (me - i) * stagger_m) % SIM_TRACK_LENGTH if stagger_m else dist
        x, z, yaw = sim_track_xz(d)
        side = ((i * 5) % 7 - 3) * 1.5                      # -4.5 .. +4.5 m across the track
        x, z = x + side * math.cos(yaw), z - side * math.sin(yaw)
        vx, vz = speed_ms * math.sin(yaw), speed_ms * math.cos(yaw)
        out += P.CAR_MOTION_STRUCT.pack(
            x, 1.0, z, vx, 0.0, vz,
            int(32767 * math.sin(yaw)), 0, int(32767 * math.cos(yaw)),
            int(32767 * math.cos(yaw)), 0, int(-32767 * math.sin(yaw)),
            0.0, 0.0, 1.0, yaw, 0.0, 0.0)
    return bytes(out)


def session(t: float = 0.0, *, session_type: int = 1, safety_car: int = 0,
            marshal_flags: dict[int, int] | None = None, track_id: int = 11,
            weather: int = 0, tail_overrides: dict[int, int] | None = None, total_laps: int = 5,
            **hdr) -> bytes:
    """Session packet. tail_overrides maps tail field index -> value (index 18 = ruleSet...)."""
    out = bytearray(header(PacketId.SESSION, session_time=t, **hdr))
    out += P._SESSION_HEAD.pack(weather, 31, 24, total_laps, SIM_TRACK_LENGTH, session_type, track_id, 0,
                                3000, 3600, 80, 0, 0, 255, 0, SIM_MARSHAL_ZONES)
    flags = marshal_flags or {}
    for z in range(SIM_MARSHAL_ZONES):
        out += P._MARSHAL_ZONE.pack(z / SIM_MARSHAL_ZONES, flags.get(z, 0))
    out += P._SESSION_MID.pack(safety_car, 0, 0)
    out += bytes(P.MAX_FORECAST_SAMPLES * P._FORECAST.size)
    tail = [0] * 67
    for idx, val in {17: 27, 18: 1 if session_type == 15 else 0, 20: 4, 33: 0, 34: 1,
                     36: 2, 37: 1, 38: 2, 42: 0, 43: 0, 45: 2, 47: 1, 49: 2,
                     52: 1, 65: SIM_SECTOR_STARTS[0], 66: SIM_SECTOR_STARTS[1],
                     **(tail_overrides or {})}.items():
        tail[idx] = val
    out += P._SESSION_TAIL.pack(*tail)
    return bytes(out)


def participants(**hdr) -> bytes:
    out = bytearray(header(PacketId.PARTICIPANTS, **hdr))
    out += struct.pack("<B", len(NAMES))
    for i in range(MAX_CARS):
        name = NAMES[i].encode()[:31] if i < len(NAMES) else b""
        out += P.PARTICIPANT_STRUCT.pack(
            0 if i == 0 else 1, 255 if i == 0 else i, 0, i % 10, 0, i + 1, 10,
            name.ljust(32, b"\x00"), 1, 1, 0, 3 if i == 0 else 255, 2,
            255, 0, 0, 0, 255, 0, 0, 0, 0, 0, 0, 0)
    return bytes(out)


def event(code: str, *values, **hdr) -> bytes:
    fmt, names = P.EVENT_DETAIL_FORMATS[code]
    details = struct.pack(fmt, *values) if names else b""
    data = header(PacketId.EVENT, **hdr) + code.encode("ascii") + details
    return _pad(data, PacketId.EVENT)


def session_history(car_idx: int = 0, num_laps: int = 3, **hdr) -> bytes:
    out = bytearray(header(PacketId.SESSION_HISTORY, **hdr))
    out += struct.pack("<7B", car_idx, num_laps, 1, 2, 1, 2, 3)
    for i in range(P.MAX_LAPS_IN_HISTORY):
        out += P._LAP_HISTORY.pack(84_000 + 250 * i if i < num_laps else 0,
                                   28_000, 0, 29_000, 0, 27_000, 0, 0x0F if i < num_laps else 0)
    out += P._STINT_HISTORY.pack(255, 18, 17) + bytes(7 * 3)
    return bytes(out)


def tyre_sets(car_idx: int = 0, **hdr) -> bytes:
    out = bytearray(header(PacketId.TYRE_SETS, **hdr))
    out += struct.pack("<B", car_idx)
    for i in range(P.NUM_TYRE_SETS):
        out += P.TYRE_SET_STRUCT.pack(18, 17, 5 * (i % 3), 1 if i != 4 else 0, 1, 20, 25, 0, 1 if i == 4 else 0)
    out += struct.pack("<B", 4)
    return bytes(out)


def final_classification(**hdr) -> bytes:
    out = bytearray(header(PacketId.FINAL_CLASSIFICATION, **hdr))
    out += struct.pack("<B", 3)
    for i in range(MAX_CARS):
        if i < 3:
            out += P.FINAL_CLASSIFICATION_STRUCT.pack(
                i + 1, 5, i + 1, 25 - 7 * i, 1, 3, 2, 83_000 + 100 * i, 430.5 + i, 0, 0, 1,
                18, 0, 0, 0, 0, 0, 0, 0, 17, 0, 0, 0, 0, 0, 0, 0, 5, 0, 0, 0, 0, 0, 0, 0)
        else:
            out += bytes(P.FINAL_CLASSIFICATION_STRUCT.size)
    return bytes(out)


# --------------------------------------------------------------------------
# Fake game
# --------------------------------------------------------------------------
# These zones exist ONLY inside the simulator. The real game does not publish
# them; the learner has to discover them from drs_allowed / activation distance.
SIM_DRS_ZONES = [(400.0, 1100.0), (3800.0, 4500.0)]
SIM_DETECTION_LEAD_M = 200.0

# Scenario timeline (seconds): yellow flag in marshal zone 3 10-20, penalty at 15,
# collision 20, retirement 22, disqualification 24, track-limits penalty 26, collision penalty 28,
# safety car 30-40 (DRS disabled at 30, re-enabled at 42), red flag at 50,
# lights out at 54, pit stop 60-64, chequered flag 2 s before the end.
SIM_YELLOW_ZONE, SIM_YELLOW_WINDOW = 3, (10.0, 20.0)
SIM_SC_WINDOW = (30.0, 40.0)


def scenario_state(t: float, lap_time: float) -> dict:
    lap = int(t // lap_time) + 1
    dist = (t % lap_time) / lap_time * SIM_TRACK_LENGTH
    safety_car = 1 if SIM_SC_WINDOW[0] <= t < SIM_SC_WINDOW[1] else 0
    flags = {SIM_YELLOW_ZONE: 3} if SIM_YELLOW_WINDOW[0] <= t < SIM_YELLOW_WINDOW[1] else {}
    pit = 1 if 60 <= t < 62 else 2 if 62 <= t < 64 else 0
    drs_enabled = not (SIM_SC_WINDOW[0] <= t < 42.0 or 50.0 <= t < 54.0)
    allowed, act = 0, 0
    if drs_enabled and not pit:
        for start, end in SIM_DRS_ZONES:
            if start <= dist < end:
                allowed = 1
            elif 0 < start - dist <= SIM_DETECTION_LEAD_M:
                act = int(start - dist)
    zone = int(dist / SIM_TRACK_LENGTH * SIM_MARSHAL_ZONES)
    return dict(lap=lap, dist=dist, safety_car=safety_car, flags=flags, pit=pit,
                allowed=allowed, act=act, fia_flag=flags.get(zone, 0),
                penalties=5 if t >= 15 else 0)


# "Pace" scenario (--pace): a clean, race-like run for the 15-second engineer.
#   gap behind: 2.6 s closing at 0.02 s/s until 45 s, then growing until 90 s, then flat
#   tyre wear : rises 0.3 %/s; a pit stop at 100-104 s fits fresh tyres
#   top speed : constant until 50 s, then falls 0.2 km/h per second (a "fall-off")
SIM_STRAIGHTS = [(400.0, 1100.0), (3800.0, 4500.0)]


SIM_BASE_LAP_S = 84.5                 # the fake car's lap time on fresh tyres, and with a full fuel load
SIM_START_FUEL_KG = 100.0
SIM_FUEL_PER_LAP_KG = 1.6
SIM_FUEL_GAIN_S_PER_KG = 0.03         # a lighter car is quicker


def degrade_lap_ms(lap: int, lap_time: float) -> int:
    """--degrade: what the game would report as the time of the lap that has just finished.
    Wear rises 0.5 %/s (6 %/lap at the default 12 s lap); the car gets quicker as fuel burns,
    and slower as the average wear passes 45 %."""
    if lap <= 1:
        return 0
    t_end = (lap - 1) * lap_time
    avg = 10.0 + 0.5 * t_end + 1.375
    burnt = SIM_FUEL_PER_LAP_KG * (lap - 1)
    secs = SIM_BASE_LAP_S - SIM_FUEL_GAIN_S_PER_KG * burnt + 0.003 * max(0.0, avg - 45.0) ** 2
    return int(secs * 1000)


def pace_state(t: float, lap_time: float, degrade: bool = False) -> dict:
    gap = 2.6 - 0.02 * t if t < 45 else 1.7 + 0.02 * (t - 45) if t < 90 else 2.6
    pit = 0 if degrade else 1 if 100 <= t < 102 else 2 if 102 <= t < 104 else 0
    base = (10.0 + 0.5 * t) if degrade else 10.0 + 0.3 * t if t < 102 else 2.0 + 0.3 * (t - 102)
    wear = (base + 3.0, base + 2.0, base + 0.5, base)           # RL, RR, FL, FR
    lap = int(t // lap_time) + 1
    dist = (t % lap_time) / lap_time * SIM_TRACK_LENGTH
    fade = 0.2 * max(0.0, t - 50.0)
    on_straight = any(a <= dist < b for a, b in SIM_STRAIGHTS)
    if on_straight:
        a, b = next((a, b) for a, b in SIM_STRAIGHTS if a <= dist < b)
        car0 = (250 + 60 * (dist - a) / (b - a) - fade, 1.0, 0.0)
    else:
        car0 = (150, 0.5, 0.0)
    return dict(gap_ms=int(gap * 1000), wear=wear, pit=pit, car0=car0, lap=lap, dist=dist,
                fuel=SIM_START_FUEL_KG - SIM_FUEL_PER_LAP_KG * t / lap_time)


def run_simulator(host: str, port: int, rate: int, seconds: float, drop: float,
                  packet_format: int, fps: int = 60, lap_time: float = 85.0,
                  session_type: int = 1, pace: bool = False, player: int = 0,
                  degrade: bool = False, total_laps: int = 5) -> None:
    rng = random.Random(1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    stride = max(1, fps // rate)
    frame, sent, dropped = 0, 0, 0
    tick = 0
    start = time.monotonic()
    print(f"simulating a game at {rate} Hz -> {host}:{port} for {seconds:.0f}s "
          f"(format {packet_format}, lap {lap_time:.0f}s, drop {drop:.0%})")

    def send(data: bytes, droppable: bool = False) -> None:
        nonlocal sent, dropped
        if packet_format != 2025:
            data = struct.pack("<H", packet_format) + data[2:]
        if droppable and rng.random() < drop:
            dropped += 1
            return
        sock.sendto(data, (host, port))
        sent += 1

    def crossed(at: float, t: float, prev: float) -> bool:
        return prev < at <= t

    send(event("SSTA", frame=frame))
    prev_t = -1.0
    while time.monotonic() - start < seconds:
        t = tick / rate
        h = {"frame": frame, "player": player}
        sc = scenario_state(t, lap_time)
        pc = pace_state(t, lap_time, degrade) if pace else None
        if pc:  # clean race-like run: no flags, safety car or penalties
            sc = dict(lap=pc["lap"], dist=pc["dist"], safety_car=0, flags={}, pit=pc["pit"],
                      allowed=0, act=0, fia_flag=0, penalties=0)
        lap_kw = dict(lap=sc["lap"], lap_distance=sc["dist"], pit_status=sc["pit"],
                      penalties=sc["penalties"])
        if pc and degrade:
            lap_kw["last_lap_ms"] = degrade_lap_ms(pc["lap"], lap_time)
        if pc:
            lap_kw["gap_behind_ms"] = pc["gap_ms"]
            # the rest of the field: gaps that wobble a little, so a dashboard has something to show
            lap_kw["deltas_ms"] = {i: int(900 + 350 * ((i * 7) % 5) + 150 * math.sin(t / 7 + i))
                                   for i in range(1, 20) if i != player + 1}
        send(motion(t=t, dist=sc["dist"], stagger_m=SIM_STAGGER_M, **h), True)
        send(lap_data(t=t, stagger_m=SIM_STAGGER_M, **lap_kw, **h), True)
        send(car_telemetry(t=t, car0=pc["car0"] if pc else None, **h), True)
        send(car_status(t=t, drs_allowed=sc["allowed"], drs_distance=sc["act"],
                        fia_flag=sc["fia_flag"], **({"fuel": pc["fuel"]} if degrade and pc else {}),
                        per_car=sim_drs_per_car(sc["dist"], player) if pc else None, **h), True)
        if tick % max(1, rate // 10) == 0:
            send(car_damage(t=t, **({"tyre_wear": pc["wear"]} if pc else {}), **h))
        if tick % max(1, rate // 2) == 0:
            send(session(t=t, session_type=session_type, safety_car=sc["safety_car"],
                         marshal_flags=sc["flags"], total_laps=total_laps, **h))
            send(blank(PacketId.CAR_SETUPS, session_time=t, **h))
        if tick % (rate * 5) == 0:
            send(participants(session_time=t, **h))
        send(session_history(car_idx=tick % 20, session_time=t, **h))
        send(tyre_sets(car_idx=tick % 20, session_time=t, **h))
        ev = dict(session_time=t, **h)
        if pace:
            if crossed(seconds - 2, t, prev_t):
                send(event("CHQF", **ev))
            prev_t = t
            tick += 1
            frame += stride
            time.sleep(max(0.0, start + tick / rate - time.monotonic()))
            continue
        if crossed(10, t, prev_t):
            send(event("FTLP", 3, 83.456, **ev))
        if crossed(12, t, prev_t):
            send(event("FTLP", player, 82.317, **ev))        # you set the fastest lap
        if crossed(15, t, prev_t):
            send(event("PENA", 4, 7, 0, 255, 5, 2, 0, **ev))
        if crossed(20, t, prev_t):
            send(event("COLL", 3, 5, **ev))
        if crossed(22, t, prev_t):
            send(event("RTMT", 7, 3, **ev))
        if crossed(24, t, prev_t):
            send(event("PENA", 6, 21, 9, 255, 0, 2, 0, **ev))
        if crossed(26, t, prev_t):
            send(event("PENA", 4, 26, 4, 255, 5, 2, 0, **ev))
        if crossed(28, t, prev_t):
            send(event("PENA", 4, 4, 3, 5, 5, 2, 0, **ev))
        if crossed(SIM_SC_WINDOW[0], t, prev_t):
            send(event("SCAR", 1, 0, **ev))
            send(event("DRSD", 1, **ev))
        if crossed(SIM_SC_WINDOW[1], t, prev_t):
            send(event("SCAR", 1, 1, **ev))
        if crossed(42, t, prev_t):
            send(event("DRSE", **ev))
        if crossed(50, t, prev_t):
            send(event("RDFL", **ev))
            send(event("DRSD", 2, **ev))
        if crossed(54, t, prev_t):
            send(event("LGOT", **ev))
            send(event("DRSE", **ev))
        if crossed(seconds - 2, t, prev_t):
            send(event("CHQF", **ev))
            send(final_classification(session_time=t, **h))
        prev_t = t
        tick += 1
        frame += stride
        time.sleep(max(0.0, start + tick / rate - time.monotonic()))
    print(f"done: sent {sent} packets, deliberately dropped {dropped}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        description="Fake F1 25 game: sends synthetic UDP telemetry, including a scripted "
                    "flags/DRS scenario (yellow 10-20s, penalty 15s, collision/retirement/DSQ/penalties 20-28s, safety car 30-40s, "
                    "red flag 50s, lights out 54s, pit stop 60-64s).")
    p.add_argument("--host", default="127.0.0.1", help="receiver address (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=20777)
    p.add_argument("--rate", type=int, default=20, help="send rate in Hz: 10, 20, 30 or 60")
    p.add_argument("--seconds", type=float, default=30.0)
    p.add_argument("--lap-time", type=float, default=85.0,
                   help="seconds per lap; use ~12 with --seconds 75 to see DRS learning")
    p.add_argument("--session-type", type=int, default=1,
                   help="session type id (1 = Practice 1, 15 = Race)")
    p.add_argument("--player", type=int, default=0, metavar="N",
                   help="which car is you, 0-19 (default 0 = leading). Use e.g. 8 to be midfield")
    p.add_argument("--pace", action="store_true",
                   help="clean race-like run for the 15 s engineer: gap behind closes then grows, "
                        "tyres wear, top speed falls off, pit stop at 100 s "
                        "(use with --session-type 15 --lap-time 12 --seconds 120)")
    p.add_argument("--degrade", action="store_true",
                   help="with --pace: no pit stop, tyres wear 0.5 %%/s and lap times fall off "
                        "(for the box calls; use --total-laps 30 --seconds 160 --lap-time 12)")
    p.add_argument("--total-laps", type=int, default=5, help="race length the fake game reports")
    p.add_argument("--drop", type=float, default=0.0,
                   help="probability (0-1) of dropping each motion/lap/telemetry/status packet")
    p.add_argument("--format", type=int, default=2025, dest="packet_format",
                   help="packet format to claim in the header (try 2026 to test the warning)")
    a = p.parse_args(argv)
    try:
        run_simulator(a.host, a.port, a.rate, a.seconds, a.drop, a.packet_format,
                      lap_time=a.lap_time, session_type=a.session_type, pace=a.pace, player=a.player,
                      degrade=a.degrade, total_laps=a.total_laps)
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
