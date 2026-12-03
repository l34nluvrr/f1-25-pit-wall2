"""Pit-wall dashboard (Stage 7): a web page served from this program, for a second monitor or phone.

Open  http://localhost:8080  in a browser. Nothing is installed and nothing leaves your
network: this is a tiny web server built into the program (Python standard library only).

  GET  /            the page (f1engineer/web/index.html)
  GET  /api/state   JSON snapshot of the race, plus any new feed entries (?since=ID)
  GET  /api/map     the learned outline of the track (the page fetches it when its "rev" changes)
  GET  /api/standings  every car, with all its gaps (only fetched while the full-field table is open)
  POST /api/ask     {"q": "gap behind"} -> {"answer": "..."}   (same radio as typing)

The page polls /api/state a few times a second, so the server never needs to push.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlparse

from .engineer import RACE_SESSION_TYPES, WHEELS, speakable_name
from .protocol import FIA_FLAGS, SESSION_TYPES, TRACKS, WEATHER, VISUAL_COMPOUND, lookup
from .trackmap import BIN_M

log = logging.getLogger("f1engineer.dashboard")

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
RESULT_ACTIVE = 2
LADDER_SPAN = 3            # cars shown ahead of and behind you (the leader is always shown)
DRS_RANGE_S = 1.0
ERS_MAX_J = 4_000_000.0
STALE_AFTER_S = 3.0        # no packets for this long = "waiting for telemetry"


RESULT_FINISHED = 3
OUT_STATUSES = {4: "DNF", 5: "DSQ", 6: "NC", 7: "OUT"}    # result_status -> label for cars no longer running


def build_standings(tracker, radio) -> dict:
    """Every car in the session with all its gaps, for the full-field table.

    Gaps exist only in races and sprints (the game gives none in practice or qualifying, so they are
    None there). `interval_s` is the gap to the car directly ahead, `leader_s` the gap to P1, `to_you_s`
    the gap to you (negative = ahead of you). `laps_down` is how many whole laps a car is behind P1."""
    st = tracker.state
    snap = radio.snapshot()
    if snap is None:
        return {"ready": False, "rows": [], "out": []}
    cars, me_idx = snap.cars, snap.me
    me = cars[me_idx]
    is_race = st.session_type in RACE_SESSION_TYPES
    length = st.track.length_m if st.track else 0
    ranked = sorted(((i, c) for i, c in enumerate(cars)
                     if c.position > 0 and c.result_status in (RESULT_ACTIVE, RESULT_FINISHED)),
                    key=lambda ic: ic[1].position)
    leader = ranked[0][1] if ranked and ranked[0][1].position == 1 else None

    def name_of(i: int) -> str:
        n = st.names[i] if i < len(st.names) else ""
        return speakable_name(n) if n else f"Car {i}"

    def to_you(c) -> float | None:
        if not is_race:
            return None
        if c is me:
            return 0.0
        if (c.position != 1 and c.delta_to_leader_ms <= 0) or (me.position != 1 and me.delta_to_leader_ms <= 0):
            return None
        return round((c.delta_to_leader_ms - me.delta_to_leader_ms) / 1000.0, 3)

    rows = []
    for idx, c in ranked:
        stat = snap.all_status[idx] if idx < len(snap.all_status) else None
        has_gap = is_race and (c.position == 1 or c.delta_to_leader_ms > 0)
        down = 0
        if is_race and leader is not None and length > 0 and c is not leader:
            down = max(0, int((leader.total_distance_m - c.total_distance_m) // length))
        rows.append({
            "idx": idx, "pos": c.position, "you": idx == me_idx, "name": name_of(idx),
            "team": snap.teams[idx] if idx < len(snap.teams) else -1,
            "compound": (lookup(VISUAL_COMPOUND, stat.visual_tyre_compound)
                         if stat and stat.visual_tyre_compound in (16, 17, 18, 7, 8) else ""),
            "tyre_age": stat.tyres_age_laps if stat and stat.visual_tyre_compound else None,
            "pit": c.pit_status != 0, "pit_stops": c.num_pit_stops, "last_lap_ms": c.last_lap_ms,
            "interval_s": (round(c.delta_to_car_in_front_ms / 1000.0, 3)
                           if has_gap and c.position != 1 else None),
            "leader_s": (round(c.delta_to_leader_ms / 1000.0, 3) if has_gap and c.position != 1 else None),
            "to_you_s": to_you(c), "laps_down": down,
            "penalty_s": c.penalties_s,
        })
    out = [{"idx": i, "name": name_of(i), "team": snap.teams[i] if i < len(snap.teams) else -1,
            "label": OUT_STATUSES[c.result_status]}
           for i, c in enumerate(cars) if c.result_status in OUT_STATUSES and c.position > 0]
    return {"ready": True, "race": is_race, "you_pos": me.position, "lap": me.lap_number,
            "total_laps": st.total_laps, "rows": rows, "out": out}


# --------------------------------------------------------------------------
# The feed: things the engineer said, incidents, and your radio questions
# --------------------------------------------------------------------------
class Feed:
    def __init__(self, maxlen: int = 150) -> None:
        self._items: deque[dict] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._next = 1

    def add(self, kind: str, text: str, lap: int = 0, speak: bool = False) -> None:
        """kind: engineer | incident | flag | you | radio.  speak: the hosted site reads it aloud."""
        if not text:
            return
        with self._lock:
            self._items.append({"id": self._next, "kind": kind, "text": text, "lap": lap,
                                "speak": speak, "at": time.time()})
            self._next += 1

    def since(self, last_id: int) -> list[dict]:
        with self._lock:
            return [dict(i) for i in self._items if i["id"] > last_id]

    def latest_id(self) -> int:
        with self._lock:
            return self._next - 1


# --------------------------------------------------------------------------
# Turning live data into one JSON-friendly dict
# --------------------------------------------------------------------------
def _flag(state) -> dict:
    if state.red_flag:
        return {"level": "red", "label": "Red flag"}
    sc = state.safety_car_status
    if sc == 1:
        return {"level": "sc", "label": "Safety car"}
    if sc == 2:
        return {"level": "vsc", "label": "Virtual safety car"}
    if sc == 3:
        return {"level": "formation", "label": "Formation lap"}
    if state.chequered_flag:
        return {"level": "chequered", "label": "Chequered flag"}
    if state.yellow_zone_indices or state.player.fia_flag == 3:
        return {"level": "yellow", "label": "Yellow flag"}
    return {"level": "green", "label": "Green flag"}


def _yellow_ranges(st) -> list[list[int]]:
    """Lap-distance ranges (metres) of the marshal zones that currently show a yellow flag."""
    tr = st.track
    if not tr or not tr.length_m or not tr.marshal_zone_starts:
        return []
    starts, n = tr.marshal_zone_starts, len(tr.marshal_zone_starts)
    return [[round(starts[i] * tr.length_m), round(starts[(i + 1) % n] * tr.length_m)]
            for i in st.yellow_zone_indices if i < n]


def _map_block(tracker, running, me_idx: int) -> dict:
    """Live bits for the track map: where each car is, plus DRS and yellow-flag stretches."""
    st, maps = tracker.state, tracker.maps
    cars = []
    for idx, c in running:
        xz = st.car_xz.get(idx)
        if xz is not None:
            cars.append({"idx": idx, "pos": c.position, "you": idx == me_idx,
                         "x": round(xz[0], 1), "z": round(xz[1], 1), "pit": c.pit_status != 0})
    try:
        drs = [[round(z.start_m), round(z.end_m)] for z in tracker.drs_zones(3)]
    except Exception:  # noqa: BLE001 - the map must never break the dashboard
        drs = []
    return {"rev": maps.rev, "coverage": round(maps.coverage(), 2), "cars": cars,
            "drs": drs, "yellow": _yellow_ranges(st)}


def build_map(tracker) -> dict:
    """The learned outline: one [x, z] point per BIN_M metres of lap (null where unknown)."""
    maps = tracker.maps
    return {"rev": maps.rev, "track": maps.name, "length_m": maps.length_m, "bin_m": BIN_M,
            "complete": maps.complete, "outline": [list(p) if p else None for p in maps.outline()]}


def build_state(tracker, radio, engineer=None, feed: Feed | None = None, since: int = 0,
                advisor=None) -> dict:
    """Everything the page needs. Safe to call before any data has arrived."""
    st = tracker.state
    snap = radio.snapshot()
    out: dict = {"connected": False, "feed": feed.since(since) if feed else [],
                 "feed_last": feed.latest_id() if feed else 0,
                 "box": advisor.current() if advisor is not None else None}
    if snap is None:
        return out
    out["connected"] = snap.age_s < STALE_AFTER_S
    out["age_s"] = round(snap.age_s, 1)

    me_idx, cars = snap.me, snap.cars
    me = cars[me_idx]
    is_race = st.session_type in RACE_SESSION_TYPES
    names = st.names
    drs_enabled = (st.drs_race_control is not False and st.safety_car_status == 0
                   and not st.red_flag)

    out["session"] = {
        "track": lookup(TRACKS, st.track.track_id) if st.track else "",
        "type": lookup(SESSION_TYPES, st.session_type), "race": is_race,
        "lap": me.lap_number, "total_laps": st.total_laps,
        "weather": lookup(WEATHER, st.weather), "air_c": st.air_temp_c, "track_c": st.track_temp_c,
        "time_left_s": st.time_left_s,
    }
    out["flag"] = _flag(st)

    # ---- ladder -----------------------------------------------------------
    running = sorted(((i, c) for i, c in enumerate(cars)
                      if c.position > 0 and c.result_status == RESULT_ACTIVE),
                     key=lambda ic: ic[1].position)
    my_pos = me.position

    def rel_gap(c) -> float | None:
        if c is me:
            return 0.0
        if c.position != 1 and c.delta_to_leader_ms <= 0:
            return None                                  # the game has not given a gap yet
        if my_pos != 1 and me.delta_to_leader_ms <= 0:
            return None
        return (c.delta_to_leader_ms - me.delta_to_leader_ms) / 1000.0

    rows = []
    for idx, c in running:
        if abs(c.position - my_pos) > LADDER_SPAN and c.position != 1:
            continue
        stat = snap.all_status[idx] if idx < len(snap.all_status) else None
        gap = rel_gap(c)
        rows.append({
            "idx": idx, "pos": c.position, "you": idx == me_idx,
            "name": speakable_name(names[idx]) if idx < len(names) and names[idx] else f"Car {idx}",
            "team": snap.teams[idx] if idx < len(snap.teams) else -1,
            "gap_s": None if gap is None else round(gap, 3),
            "pit": c.pit_status != 0,
            "compound": (lookup(VISUAL_COMPOUND, stat.visual_tyre_compound)
                         if stat and stat.visual_tyre_compound in (16, 17, 18, 7, 8) else ""),
            "tyre_age": stat.tyres_age_laps if stat and stat.visual_tyre_compound else None,
            "drs": False,
        })
    behind = next((r for r in rows if r["pos"] == my_pos + 1), None)
    ahead = next((r for r in rows if r["pos"] == my_pos - 1), None)
    if is_race and drs_enabled and behind and behind["gap_s"] is not None \
            and 0 < behind["gap_s"] < DRS_RANGE_S and not behind["pit"]:
        behind["drs"] = True
    in_range_ahead = bool(is_race and drs_enabled and ahead and ahead["gap_s"] is not None
                          and -DRS_RANGE_S < ahead["gap_s"] < 0 and not ahead["pit"])
    out["ladder"] = rows
    out["field"] = len(running)

    # ---- you ---------------------------------------------------------------
    t, s, d = snap.telemetry, snap.status, snap.damage
    wear = None
    if d is not None:                                    # game order RL, RR, FL, FR -> show FL FR RL RR
        rl, rr, fl, fr = d.tyres_wear_pct
        wear = {"fl": fl, "fr": fr, "rl": rl, "rr": rr, "avg": (rl + rr + fl + fr) / 4,
                "worst": WHEELS[max(range(4), key=lambda i: d.tyres_wear_pct[i])]}
    out["you"] = {
        "idx": me_idx, "pos": my_pos,
        "name": speakable_name(names[me_idx]) if me_idx < len(names) and names[me_idx] else "You",
        "last_lap_ms": me.last_lap_ms, "best_lap_ms": snap.best_lap_ms,
        "current_lap_ms": me.current_lap_ms,
        "penalties_s": me.penalties_s, "warnings": me.total_warnings,
        "pit": me.pit_status != 0, "pit_stops": me.num_pit_stops,
        "speed": t.speed_kph if t else None, "throttle": t.throttle if t else None,
        "brake": t.brake if t else None, "gear": t.gear if t else None,
        "drs_open": bool(t.drs) if t else False, "top_speed": snap.top_speed,
        "drs_available": bool(s.drs_allowed) if s else False,
        "drs_range_ahead": in_range_ahead,
        "fuel_kg": s.fuel_in_tank if s else None, "fuel_laps": s.fuel_remaining_laps if s else None,
        "ers_pct": max(0.0, min(100.0, s.ers_store_energy_j / ERS_MAX_J * 100)) if s else None,
        "compound": (lookup(VISUAL_COMPOUND, s.visual_tyre_compound) if s else ""),
        "tyre_age": s.tyres_age_laps if s else None,
        "wear": wear,
    }

    out["map"] = _map_block(tracker, running, me_idx)

    # ---- engineer ----------------------------------------------------------
    if engineer is not None:
        out["history"] = list(engineer.history)[-40:]
        rep = engineer.last_report
        out["engineer"] = {"summary": rep.summary if rep else "", "paused": rep.paused if rep else None}
    return out


# --------------------------------------------------------------------------
# The web server
# --------------------------------------------------------------------------
class DashboardServer:
    def __init__(self, get_state: Callable[[int], dict], ask: Callable[[str], str],
                 host: str = "127.0.0.1", port: int = 8080,
                 get_map: Callable[[], dict] | None = None,
                 get_standings: Callable[[], dict] | None = None,
                 get_gt7: Callable[[], dict] | None = None) -> None:
        self._get_state, self._ask, self._get_map = get_state, ask, get_map
        self._get_gt7 = get_gt7
        self._get_standings = get_standings
        self.host, self.port = host, port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        handler = self._make_handler()
        try:
            self._httpd = ThreadingHTTPServer((self.host, self.port), handler)
        except OSError as exc:
            raise OSError(f"cannot start the dashboard on {self.host}:{self.port} ({exc}). "
                          f"Is another copy running? Try --dashboard-port 8081.") from exc
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]       # real port when 0 was requested
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="dashboard",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    @property
    def url(self) -> str:
        host = "localhost" if self.host in ("127.0.0.1", "0.0.0.0") else self.host
        return f"http://{host}:{self.port}"

    def _make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "F1Engineer"

            def log_message(self, fmt, *args):          # keep the console clean
                log.debug("%s - %s", self.address_string(), fmt % args)

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code: int, payload: dict) -> None:
                self._send(code, json.dumps(payload, default=str).encode("utf-8"),
                           "application/json; charset=utf-8")

            def do_GET(self):  # noqa: N802
                url = urlparse(self.path)
                if url.path in ("/", "/index.html"):
                    try:
                        with open(os.path.join(WEB_DIR, "index.html"), "rb") as f:
                            self._send(200, f.read(), "text/html; charset=utf-8")
                    except OSError:
                        self._send(500, b"index.html is missing from f1engineer/web", "text/plain")
                elif url.path == "/api/state":
                    try:
                        since = int(parse_qs(url.query).get("since", ["0"])[0])
                    except ValueError:
                        since = 0
                    try:
                        self._json(200, server._get_state(since))
                    except Exception:  # noqa: BLE001
                        log.exception("building dashboard state failed")
                        self._json(500, {"error": "state failed, see the console"})
                elif url.path == "/api/standings" and server._get_standings is not None:
                    try:
                        self._json(200, server._get_standings())
                    except Exception:  # noqa: BLE001
                        log.exception("building the standings failed")
                        self._json(500, {"error": "standings failed, see the console"})
                elif url.path == "/api/gt7":
                    try:
                        self._json(200, server._get_gt7() if server._get_gt7 else {"enabled": False})
                    except Exception:  # noqa: BLE001
                        log.exception("building the GT7 state failed")
                        self._json(500, {"error": "GT7 state failed, see the console"})
                elif url.path == "/api/map" and server._get_map is not None:
                    try:
                        self._json(200, server._get_map())
                    except Exception:  # noqa: BLE001
                        log.exception("building the track map failed")
                        self._json(500, {"error": "map failed, see the console"})
                else:
                    self._send(404, b"not found", "text/plain")

            def do_POST(self):  # noqa: N802
                if urlparse(self.path).path != "/api/ask":
                    self._send(404, b"not found", "text/plain")
                    return
                if "application/json" not in self.headers.get("Content-Type", ""):
                    self._json(415, {"error": "send JSON"})
                    return
                try:
                    length = min(int(self.headers.get("Content-Length", "0")), 4096)
                    q = str(json.loads(self.rfile.read(length) or b"{}").get("q", "")).strip()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "bad request"})
                    return
                if not q:
                    self._json(400, {"error": "empty question"})
                    return
                self._json(200, {"answer": server._ask(q[:300])})

        return Handler
