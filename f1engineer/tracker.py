"""Race state tracker (Stage 2).

Subscribes to decoded packets and keeps one coherent picture of the session:
track and sectors, rules in force, flags (FIA, marshal zones, safety car, red
flag), race-control DRS status, the player's lap/pit/penalty state, and learned
DRS zones / detection points.

Later stages read `tracker.state` / `tracker.snapshot()` or subscribe to the
`StateChange` events it emits when something meaningful changes. A "snapshot"
event is also emitted periodically; consumers that only care about changes
should ignore kind == "snapshot".
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .dispatcher import PacketDispatcher
from .drs import DrsLearner, DrsZone, TrackStore
from .trackmap import MIN_SPEED_MS, TrackMapLearner
from .protocol import (
    FIA_FLAGS, MAX_CARS, PIT_STATUS, SAFETY_CAR, SESSION_TYPES, TRACKS, WEATHER,
    Packet, PacketId, SessionRules, lookup,
)
from .incidents import (
    collision_sentence, disqualified_sentence, penalty_sentence, retirement_sentence,
)
from .rules import (
    DRS_DISABLED_REASONS, SAFETY_CAR_EVENTS,
    SAFETY_CAR_TYPES, describe_rules, label,
)

log = logging.getLogger("f1engineer.tracker")

FLAG_YELLOW = 3
LOOKAHEAD_YELLOW_M = 600.0
NEAR_POSITIONS = 3          # a fastest lap by a driver this close to you (either side) is spoken


@dataclass(frozen=True, slots=True)
class StateChange:
    kind: str
    detail: str
    session_time: float
    data: dict = field(default_factory=dict)


@dataclass
class TrackInfo:
    track_id: int
    name: str
    length_m: int
    sector2_start_m: float
    sector3_start_m: float
    pit_speed_limit_kph: int
    marshal_zone_starts: tuple[float, ...] = ()   # fractions of a lap

    def sector_at(self, distance_m: float) -> int | None:
        """1, 2 or 3; None if the sector boundaries are unknown."""
        if self.sector2_start_m <= 0 or self.sector3_start_m <= 0:
            return None
        if distance_m < self.sector2_start_m:
            return 1
        return 2 if distance_m < self.sector3_start_m else 3

    def marshal_zone_at(self, distance_m: float) -> int | None:
        starts = self.marshal_zone_starts
        if not starts or not self.length_m:
            return None
        frac = (distance_m % self.length_m) / self.length_m
        idx = None
        for i, s in enumerate(starts):
            if frac >= s:
                idx = i
        return idx if idx is not None else len(starts) - 1  # before first start = last zone wraps


@dataclass
class PlayerState:
    car_index: int | None = None
    name: str = ""
    position: int = 0
    lap_number: int = 0
    sector: int = 0                 # 1..3 as reported by the game
    lap_distance_m: float = 0.0
    last_lap_ms: int = 0
    current_lap_invalid: bool = False
    pit_status: int = 0
    num_pit_stops: int = 0
    driver_status: int = 0
    result_status: int = 0
    penalties_s: int = 0
    total_warnings: int = 0
    corner_cutting_warnings: int = 0
    unserved_drive_through: int = 0
    unserved_stop_go: int = 0
    fia_flag: int = 0
    drs_allowed: bool = False
    drs_activation_distance_m: int = 0
    drs_open: bool = False
    pit_limiter_on: bool = False


@dataclass
class RaceState:
    session_uid: int | None = None
    session_type: int = 0
    track: TrackInfo | None = None
    total_laps: int = 0
    time_left_s: int = 0
    weather: int = 0
    track_temp_c: int = 0
    air_temp_c: int = 0
    game_mode: int | None = None
    rule_set: int | None = None
    session_length: int | None = None
    rules: SessionRules | None = None
    safety_car_status: int = 0
    marshal_flags: tuple[int, ...] = ()
    red_flag: bool = False
    chequered_flag: bool = False
    lights_out: bool = False
    start_lights: int = 0
    drs_race_control: bool | None = None     # None = no DRSE/DRSD seen yet
    drs_disabled_reason: int | None = None
    pit_window_ideal_lap: int = 0
    pit_window_latest_lap: int = 0
    player: PlayerState = field(default_factory=PlayerState)
    names: list[str] = field(default_factory=list)
    positions: dict[int, int] = field(default_factory=dict)   # car index -> race position (running cars)
    car_xz: dict[int, tuple[float, float, float]] = field(default_factory=dict)  # car -> (x, z, yaw)
    session_time: float = 0.0

    @property
    def yellow_zone_indices(self) -> tuple[int, ...]:
        return tuple(i for i, f in enumerate(self.marshal_flags) if f == FLAG_YELLOW)


class RaceStateTracker:
    def __init__(self, data_dir: str | None = "track_data", *, learn_drs: bool = True,
                 snapshot_interval_s: float = 10.0) -> None:
        self.state = RaceState()
        self.drs = DrsLearner(TrackStore(data_dir) if (data_dir and learn_drs) else None)
        self.maps = TrackMapLearner(TrackStore(data_dir, "map") if (data_dir and learn_drs) else None)
        self._car_lap: list[tuple[float, int, int, int]] = []   # per car: distance, pit, driver, result status
        self._learn = learn_drs
        self._subs: list[Callable[[StateChange], None]] = []
        self._snapshot_interval = snapshot_interval_s
        self._last_snapshot = time.monotonic()
        self.subscriber_errors = 0
        self._reset_incidents()
        self._handlers = {
            PacketId.SESSION: self._on_session,
            PacketId.MOTION: self._on_motion,
            PacketId.LAP_DATA: self._on_lap_data,
            PacketId.CAR_STATUS: self._on_car_status,
            PacketId.CAR_TELEMETRY: self._on_car_telemetry,
            PacketId.EVENT: self._on_event,
            PacketId.PARTICIPANTS: self._on_participants,
        }

    def _reset_incidents(self) -> None:
        self._disqualified: set[int] = set()
        self._retired: set[int] = set()
        self._last_result: dict[int, int] = {}
        self._recent_collisions: dict[frozenset, float] = {}

    # ---- wiring ----------------------------------------------------------
    def attach(self, dispatcher: PacketDispatcher) -> None:
        dispatcher.subscribe(self.handle, self._handlers.keys())

    def subscribe(self, callback: Callable[[StateChange], None]) -> None:
        self._subs.append(callback)

    def close(self) -> None:
        """Flush learned data to disk. Call once at shutdown."""
        self.drs.save()
        self.maps.save()

    def _emit(self, kind: str, detail: str, **data: Any) -> None:
        change = StateChange(kind, detail, self.state.session_time, data)
        for cb in self._subs:
            try:
                cb(change)
            except Exception:  # noqa: BLE001 - a bad subscriber must not break tracking
                self.subscriber_errors += 1
                if self.subscriber_errors <= 3:
                    log.exception("state subscriber %r failed on %s", cb, kind)

    # ---- packet entry point ---------------------------------------------
    def handle(self, packet: Packet) -> None:
        h = packet.header
        if self.state.session_uid != h.session_uid:
            self._new_session(h.session_uid)
        st = self.state  # re-read: _new_session replaces the state object
        st.session_time = h.session_time
        pidx = h.player_car_index
        st.player.car_index = pidx if pidx < MAX_CARS else None
        fn = self._handlers.get(packet.packet_id)
        if fn:
            fn(packet)
        if self._snapshot_interval > 0:
            now = time.monotonic()
            if now - self._last_snapshot >= self._snapshot_interval:
                self._last_snapshot = now
                self._emit("snapshot", self.describe(), **self.snapshot())

    def _new_session(self, uid: int) -> None:
        old = self.state
        self.drs.save()
        self.maps.save()
        self._car_lap = []
        names = old.names
        self.state = RaceState(session_uid=uid, names=names)
        self.drs.reset_tracking()
        self._reset_incidents()
        self._emit("session_changed", f"new session (uid {uid:#x})", session_uid=uid)

    # ---- helpers ---------------------------------------------------------
    def _car(self, idx: int) -> str:
        names = self.state.names
        if 0 <= idx < len(names) and names[idx]:
            return f"{names[idx]} (car {idx})"
        return f"car {idx}"

    def _who(self, idx: int) -> str:
        names = self.state.names
        base = names[idx] if 0 <= idx < len(names) and names[idx] else f"Car {idx}"
        return f"{base} (you)" if idx == self.state.player.car_index else base

    def _eligible_for_drs_learning(self, idx: int | None = None) -> bool:
        """May this car (default: you) teach the DRS learner right now?"""
        st = self.state
        if idx is None:
            idx = st.player.car_index
        if idx is None or idx >= len(self._car_lap):
            return False
        dist, pit, _driver, result = self._car_lap[idx]
        return (pit == 0 and result == 2 and st.safety_car_status == 0 and not st.red_flag
                and st.drs_race_control is not False and dist >= 0)

    # ---- Session ---------------------------------------------------------
    def _on_session(self, packet: Packet) -> None:
        b, st = packet.body, self.state
        st.session_type = b.session_type
        st.total_laps, st.time_left_s = b.total_laps, b.session_time_left_s
        st.track_temp_c, st.air_temp_c = b.track_temp_c, b.air_temp_c
        st.game_mode, st.rule_set, st.session_length = b.game_mode, b.rule_set, b.session_length
        st.pit_window_ideal_lap, st.pit_window_latest_lap = b.pit_window_ideal_lap, b.pit_window_latest_lap

        if b.weather != st.weather:
            old = st.weather
            st.weather = b.weather
            if old or st.track is not None:  # not on the very first packet
                self._emit("weather", f"weather {lookup(WEATHER, old)} -> {lookup(WEATHER, b.weather)}",
                           old=old, new=b.weather)

        starts = tuple(s for s, _ in b.marshal_zones)
        track = TrackInfo(b.track_id, lookup(TRACKS, b.track_id), b.track_length_m,
                          b.sector2_lap_distance_start_m, b.sector3_lap_distance_start_m,
                          b.pit_speed_limit_kph, starts)
        prev = st.track
        st.track = track
        if prev is None or (prev.track_id, prev.length_m) != (track.track_id, track.length_m):
            loaded = self.drs.set_track(track.track_id, track.name, track.length_m) if self._learn else 0
            self.maps.set_track(track.track_id, track.name, track.length_m)
            self._emit("track",
                       f"{track.name} | {track.length_m} m | S2 at {track.sector2_start_m:.0f} m,"
                       f" S3 at {track.sector3_start_m:.0f} m | pit limit {track.pit_speed_limit_kph} km/h"
                       f" | {lookup(SESSION_TYPES, b.session_type)}"
                       + (f" | {loaded} saved DRS observation(s) loaded" if loaded else ""),
                       track_id=track.track_id, length_m=track.length_m)

        if st.rules != b.rules:
            first = st.rules is None
            st.rules = b.rules
            self._emit("rules", "rules in force" if first else "rules changed",
                       lines=describe_rules(b.rules, game_mode=b.game_mode,
                                            rule_set=b.rule_set, session_length=b.session_length))

        if b.safety_car_status != st.safety_car_status:
            old = st.safety_car_status
            st.safety_car_status = b.safety_car_status
            self.drs.reset_tracking()
            self._emit("safety_car_status",
                       f"safety car status: {lookup(SAFETY_CAR, old)} -> {lookup(SAFETY_CAR, b.safety_car_status)}",
                       old=old, new=b.safety_car_status)

        flags = tuple(f for _, f in b.marshal_zones)
        if flags != st.marshal_flags:
            old_y, st.marshal_flags = set(st.yellow_zone_indices), flags
            new_y = set(st.yellow_zone_indices)
            if new_y != old_y:
                self._emit_yellow_change(new_y)

    def _emit_yellow_change(self, new_y: set[int]) -> None:
        st = self.state
        if not new_y:
            self._emit("yellow_zones", "yellow flags cleared", zones=[])
            return
        track = st.track
        parts = []
        for i in sorted(new_y):
            if track and i < len(track.marshal_zone_starts):
                start_m = track.marshal_zone_starts[i] * track.length_m
                sec = track.sector_at(start_m)
                parts.append(f"zone {i} (S{sec}, {start_m:.0f} m)" if sec else f"zone {i} ({start_m:.0f} m)")
            else:
                parts.append(f"zone {i}")
        self._emit("yellow_zones", "yellow flag in " + ", ".join(parts), zones=sorted(new_y))

    # ---- Lap data --------------------------------------------------------
    def _on_lap_data(self, packet: Packet) -> None:
        st, p = self.state, self.state.player
        self._watch_results(packet.body.cars)
        st.positions = {i: c.position for i, c in enumerate(packet.body.cars) if c.position > 0}
        self._car_lap = [(c.lap_distance_m, c.pit_status, c.driver_status, c.result_status)
                         for c in packet.body.cars]
        if p.car_index is None:
            return
        d = packet.body.cars[p.car_index]
        old = PlayerState(**{k: getattr(p, k) for k in p.__dataclass_fields__})

        p.position, p.sector, p.lap_distance_m = d.position, d.sector + 1, d.lap_distance_m
        p.last_lap_ms, p.current_lap_invalid = d.last_lap_ms, d.current_lap_invalid
        p.pit_status, p.num_pit_stops = d.pit_status, d.num_pit_stops
        p.driver_status, p.result_status = d.driver_status, d.result_status
        p.penalties_s, p.total_warnings = d.penalties_s, d.total_warnings
        p.corner_cutting_warnings = d.corner_cutting_warnings
        p.unserved_drive_through, p.unserved_stop_go = d.unserved_drive_through, d.unserved_stop_go
        p.lap_number = d.lap_number

        if old.lap_number and p.lap_number > old.lap_number:
            self.drs.save()
            self.maps.save()
            self._emit("new_lap", f"lap {p.lap_number} started | last lap {_fmt_ms(d.last_lap_ms)}"
                       f" | P{p.position}", lap=p.lap_number, last_lap_ms=d.last_lap_ms)
        if p.pit_status != old.pit_status:
            self.drs.reset_tracking(p.car_index)
            self._emit("pit_status", f"pit status: {lookup(PIT_STATUS, old.pit_status)} -> "
                       f"{lookup(PIT_STATUS, p.pit_status)}", old=old.pit_status, new=p.pit_status)
        if p.penalties_s > old.penalties_s:
            self._emit("penalty_time", f"time penalties now {p.penalties_s}s (+{p.penalties_s - old.penalties_s}s)",
                       total_s=p.penalties_s)
        if p.total_warnings > old.total_warnings:
            self._emit("warning", f"warning issued ({p.total_warnings} total, "
                       f"{p.corner_cutting_warnings} for corner cutting)", total=p.total_warnings)
        if (p.unserved_drive_through, p.unserved_stop_go) != (old.unserved_drive_through, old.unserved_stop_go):
            self._emit("unserved_penalties", f"unserved: {p.unserved_drive_through} drive-through, "
                       f"{p.unserved_stop_go} stop-go", drive_through=p.unserved_drive_through,
                       stop_go=p.unserved_stop_go)
        if p.current_lap_invalid and not old.current_lap_invalid:
            self._emit("lap_invalid", "current lap invalidated")

    # ---- Motion ----------------------------------------------------------
    def _on_motion(self, packet: Packet) -> None:
        """Remember where every running car is, and let the cars teach the track map."""
        st, lap = self.state, self._car_lap
        learning = self.maps.n_bins > 0
        xz: dict[int, tuple[float, float, float]] = {}
        for i, m in enumerate(packet.body.cars):
            if i not in st.positions:
                continue
            xz[i] = (m.x, m.z, m.yaw)
            if learning and i < len(lap):
                dist, pit, driver, result = lap[i]
                if pit == 0 and driver != 0 and result == 2 and m.speed_ms >= MIN_SPEED_MS:
                    self.maps.observe(i, dist, m.x, m.z)
        st.car_xz = xz

    def _watch_results(self, cars) -> None:
        """Fallback: announce a disqualification seen only as a result-status change."""
        last = self._last_result
        for idx, c in enumerate(cars):
            prev, last[idx] = last.get(idx), c.result_status
            if prev is not None and prev != c.result_status and c.result_status == 5:
                self._announce_disqualified(idx)

    def _announce_disqualified(self, idx: int, infringement: int | None = None) -> None:
        if idx in self._disqualified:
            return
        self._disqualified.add(idx)
        self._emit("disqualification", disqualified_sentence(self._who(idx), infringement),
                   vehicle_idx=idx)

    # ---- Car status ------------------------------------------------------
    def _on_car_status(self, packet: Packet) -> None:
        st, p = self.state, self.state.player
        if p.car_index is None:
            return
        c = packet.body.cars[p.car_index]
        old_flag, old_allowed = p.fia_flag, p.drs_allowed
        p.fia_flag, p.drs_allowed = c.fia_flag, c.drs_allowed
        p.drs_activation_distance_m, p.pit_limiter_on = c.drs_activation_distance_m, c.pit_limiter_on

        if p.fia_flag != old_flag:
            self._emit("player_flag", f"flag at your car: {lookup(FIA_FLAGS, old_flag)} -> "
                       f"{lookup(FIA_FLAGS, p.fia_flag)}", old=old_flag, new=p.fia_flag)
        if p.drs_allowed != old_allowed:
            self._emit("drs_available", "DRS available" if p.drs_allowed else "DRS no longer available",
                       available=p.drs_allowed, lap_distance_m=p.lap_distance_m)
        if self._learn:
            # every running car teaches the DRS learner, not only you
            lap, cars = self._car_lap, packet.body.cars
            for idx in set(st.positions) | {p.car_index}:
                if idx >= len(lap) or idx >= len(cars):
                    continue
                cs = cars[idx]
                self.drs.observe(lap[idx][0], cs.drs_allowed, cs.drs_activation_distance_m,
                                 self._eligible_for_drs_learning(idx), car=idx)

    def _on_car_telemetry(self, packet: Packet) -> None:
        p = self.state.player
        if p.car_index is not None:
            p.drs_open = packet.body.cars[p.car_index].drs

    def _on_participants(self, packet: Packet) -> None:
        b, st = packet.body, self.state
        st.names = [x.name for x in b.participants]
        if st.player.car_index is not None and st.player.car_index < len(st.names):
            st.player.name = st.names[st.player.car_index]

    # ---- Events ----------------------------------------------------------
    def _on_event(self, packet: Packet) -> None:
        e, st = packet.body, self.state
        d, code = e.details, e.code
        if code == "SSTA":
            st.red_flag = st.chequered_flag = st.lights_out = False
            st.start_lights, st.drs_race_control = 0, None
            self._emit("session_started", "session started")
        elif code == "SEND":
            self.drs.save()
            self.maps.save()
            self._emit("session_ended", "session ended")
        elif code == "STLG":
            st.start_lights = d["num_lights"]
            self._emit("start_lights", f"start lights: {d['num_lights']}", lights=d["num_lights"])
        elif code == "LGOT":
            st.lights_out, st.red_flag = True, False
            self._emit("lights_out", "lights out")
        elif code == "DRSE":
            st.drs_race_control, st.drs_disabled_reason = True, None
            self.drs.reset_tracking()
            self._emit("drs_race_control", "DRS enabled by race control", enabled=True)
        elif code == "DRSD":
            st.drs_race_control, st.drs_disabled_reason = False, d["reason"]
            self.drs.reset_tracking()
            self._emit("drs_race_control",
                       f"DRS disabled by race control ({label(DRS_DISABLED_REASONS, d['reason'])})",
                       enabled=False, reason=d["reason"])
        elif code == "SCAR":
            self._emit("safety_car_event",
                       f"{label(SAFETY_CAR_TYPES, d['safety_car_type'])} {label(SAFETY_CAR_EVENTS, d['event_type'])}",
                       safety_car_type=d["safety_car_type"], event_type=d["event_type"])
        elif code == "RDFL":
            st.red_flag = True
            self.drs.reset_tracking()
            self._emit("red_flag", "RED FLAG")
        elif code == "CHQF":
            st.chequered_flag = True
            self._emit("chequered_flag", "chequered flag")
        elif code == "RCWN":
            self._emit("race_winner", f"race winner: {self._car(d['vehicle_idx'])}", vehicle_idx=d["vehicle_idx"])
        elif code == "PENA":
            self._on_penalty(d)
        elif code == "RTMT":
            idx = d["vehicle_idx"]
            sentence = retirement_sentence(self._who(idx), d["reason"])
            if sentence and idx not in self._retired:
                self._retired.add(idx)
                self._emit("retirement", sentence, vehicle_idx=idx, reason=d["reason"])
        elif code == "COLL":
            a, b = d["vehicle1_idx"], d["vehicle2_idx"]
            key, now = frozenset((a, b)), st.session_time
            if now - self._recent_collisions.get(key, -99.0) > 1.0:   # the game can repeat it
                self._recent_collisions[key] = now
                self._emit("collision", collision_sentence(self._who(a), self._who(b)),
                           vehicle_idx=a, other_vehicle_idx=b)
        elif code in ("DTSV", "SGSV"):
            idx = d["vehicle_idx"]
            if idx == st.player.car_index:
                what = "drive-through" if code == "DTSV" else "stop-go"
                self._emit("penalty_served", f"{what} penalty served")
        elif code == "FTLP":
            self._on_fastest_lap(d)
        elif code == "FLBK":
            self.drs.reset_tracking()
            self._emit("flashback", "flashback used")

    def _on_fastest_lap(self, d: dict) -> None:
        """The game sends FTLP each time somebody sets a new fastest lap of the session."""
        idx, secs = d["vehicle_idx"], d["lap_time_s"]
        when = _fmt_ms(int(round(secs * 1000)))
        if idx == self.state.player.car_index:
            self._emit("fastest_lap", f"That was the fastest lap, good job. {when}",
                       vehicle_idx=idx, lap_time_s=secs)
            return
        gap = self._places_from_player(idx)
        if gap is not None and 1 <= abs(gap) <= NEAR_POSITIONS:
            places = "one place" if abs(gap) == 1 else f"{abs(gap)} places"
            where = "ahead of you" if gap < 0 else "behind you"
            self._emit("fastest_lap_near",
                       f"{self._who(idx)}, {places} {where}, set the fastest lap, {when}",
                       vehicle_idx=idx, lap_time_s=secs, places=gap)
        else:
            self._emit("fastest_lap_other", f"Fastest lap: {self._who(idx)}, {when}",
                       vehicle_idx=idx, lap_time_s=secs)

    def _places_from_player(self, idx: int) -> int | None:
        """Their position minus yours: negative = ahead of you. None if either is unknown."""
        st = self.state
        mine, theirs = st.player.position, st.positions.get(idx)
        if not mine or not theirs:
            return None
        return theirs - mine

    def _on_penalty(self, d: dict) -> None:
        st = self.state
        idx, other = d["vehicle_idx"], d["other_vehicle_idx"]
        if d["penalty_type"] == 6:
            self._announce_disqualified(idx, d["infringement_type"])
            return
        sentence = penalty_sentence(
            self._who(idx), d["penalty_type"], d["infringement_type"],
            other=self._who(other) if other < MAX_CARS and other != idx else None,
            lap=d["lap_num"])
        if sentence is None:
            return
        self._emit("penalty" if idx == st.player.car_index else "penalty_other", sentence,
                   vehicle_idx=idx, penalty_type=d["penalty_type"],
                   infringement_type=d["infringement_type"], time_s=d["time_s"])

    # ---- queries ---------------------------------------------------------
    def yellow_ahead(self, max_distance_m: float = LOOKAHEAD_YELLOW_M) -> tuple[int, float] | None:
        """(marshal zone index, metres ahead; 0 if inside) of the nearest yellow zone, else None."""
        st, tr = self.state, self.state.track
        if not tr or not tr.length_m or not tr.marshal_zone_starts:
            return None
        here = st.player.lap_distance_m
        n, best = len(tr.marshal_zone_starts), None
        for i in st.yellow_zone_indices:
            if i >= n:
                continue
            start = tr.marshal_zone_starts[i] * tr.length_m
            end = (tr.marshal_zone_starts[(i + 1) % n] * tr.length_m)
            if (here - start) % tr.length_m < (end - start) % tr.length_m:
                return i, 0.0
            ahead = (start - here) % tr.length_m
            if ahead <= max_distance_m and (best is None or ahead < best[1]):
                best = (i, ahead)
        return best

    def drs_zones(self, min_observations: int = 1) -> list[DrsZone]:
        return self.drs.zones(min_observations)

    def snapshot(self) -> dict:
        st, p, tr = self.state, self.state.player, self.state.track
        nz = self.drs.next_zone(p.lap_distance_m) if tr else None
        ya = self.yellow_ahead()
        return {
            "track": tr.name if tr else None, "track_length_m": tr.length_m if tr else None,
            "session_type": lookup(SESSION_TYPES, st.session_type),
            "lap": p.lap_number, "total_laps": st.total_laps, "position": p.position,
            "sector": (tr.sector_at(p.lap_distance_m) if tr else None) or p.sector,
            "lap_distance_m": round(p.lap_distance_m, 1),
            "safety_car": lookup(SAFETY_CAR, st.safety_car_status), "red_flag": st.red_flag,
            "player_flag": lookup(FIA_FLAGS, p.fia_flag),
            "yellow_zones": list(st.yellow_zone_indices),
            "yellow_ahead": {"zone": ya[0], "metres": round(ya[1])} if ya else None,
            "drs_race_control": st.drs_race_control, "drs_available": p.drs_allowed,
            "next_drs_zone": ({"start_m": nz[0].start_m, "end_m": nz[0].end_m, "in_m": round(nz[1]),
                               "inside": nz[2], "confirmed": nz[0].confirmed} if nz else None),
            "pit_status": lookup(PIT_STATUS, p.pit_status), "penalties_s": p.penalties_s,
            "warnings": p.total_warnings,
        }

    def describe(self) -> str:
        s = self.snapshot()
        if not s["track"]:
            return "waiting for session data"
        bits = [f"{s['track']} {s['session_type']}", f"P{s['position']}",
                f"lap {s['lap']}" + (f"/{s['total_laps']}" if s["total_laps"] else "")
                + f" S{s['sector']} {s['lap_distance_m']:.0f} m",
                f"flag {s['player_flag']}", f"SC {s['safety_car']}"]
        if s["red_flag"]:
            bits.append("RED FLAG")
        if s["yellow_zones"]:
            ya = s["yellow_ahead"]
            bits.append("yellow " + (f"ahead in {ya['metres']} m (zone {ya['zone']})" if ya else
                                     f"zone(s) {','.join(map(str, s['yellow_zones']))}"))
        rc = s["drs_race_control"]
        bits.append("DRS " + ("rc-disabled" if rc is False else "available" if s["drs_available"] else "off"))
        nz = s["next_drs_zone"]
        if nz:
            bits.append("in DRS zone" if nz["inside"] else f"next DRS zone in {nz['in_m']} m"
                        + ("" if nz["confirmed"] else " (tentative)"))
        if s["penalties_s"] or s["warnings"]:
            bits.append(f"pen {s['penalties_s']}s warn {s['warnings']}")
        return " | ".join(bits)


def _fmt_ms(ms: int) -> str:
    if ms <= 0:
        return "-:--.---"
    m, rem = divmod(ms, 60_000)
    return f"{m}:{rem / 1000:06.3f}"
