"""Human-readable, throttled terminal output (Stage 1 verification aid).

This is just one subscriber on the PacketDispatcher. Later stages add their own
subscribers and this one can simply be switched off with --quiet.
"""
from __future__ import annotations

import time
from typing import Callable

from .dispatcher import PacketDispatcher
from .protocol import (
    ACTUAL_COMPOUND, DRIVER_STATUS, ERS_MODE, EVENT_NAMES, FIA_FLAGS, FUEL_MIX,
    MAX_CARS, PIT_STATUS, PLATFORMS, RESULT_STATUS, SAFETY_CAR, SESSION_TYPES,
    TEAMS, TRACKS, VISUAL_COMPOUND, WEATHER, Packet, PacketId, lookup,
)

CATEGORIES: dict[str, PacketId] = {
    "session": PacketId.SESSION,
    "lap": PacketId.LAP_DATA,
    "telemetry": PacketId.CAR_TELEMETRY,
    "status": PacketId.CAR_STATUS,
    "damage": PacketId.CAR_DAMAGE,
    "event": PacketId.EVENT,
    "participants": PacketId.PARTICIPANTS,
    "history": PacketId.SESSION_HISTORY,
    "tyres": PacketId.TYRE_SETS,
    "final": PacketId.FINAL_CLASSIFICATION,
}


def fmt_ms(ms: int) -> str:
    if ms <= 0:
        return "-:--.---"
    minutes, rem = divmod(ms, 60_000)
    return f"{minutes}:{rem / 1000:06.3f}"


def _wheels(values, fmt: str = "{}") -> str:
    labels = ("RL", "RR", "FL", "FR")
    return " ".join(f"{l} {fmt.format(v)}" for l, v in zip(labels, values))


def _gear(g: int) -> str:
    return "R" if g < 0 else "N" if g == 0 else str(g)


class TerminalPrinter:
    def __init__(self, show: set[str] | None = None, interval: float = 1.0,
                 ignore_events: tuple[str, ...] = ("BUTN",),
                 all_overtakes: bool = False,
                 out: Callable[[str], None] | None = None) -> None:
        names = set(CATEGORIES) if not show else set(show)
        unknown = names - set(CATEGORIES)
        if unknown:
            raise ValueError(f"unknown --show categories: {', '.join(sorted(unknown))}. "
                             f"Choose from: {', '.join(CATEGORIES)}")
        self._ids = {CATEGORIES[n] for n in names}
        self._interval = interval
        self._ignore_events = set(ignore_events)
        self._all_overtakes = all_overtakes
        self._out = out or (lambda s: print(s, flush=True))
        self._last: dict[str, float] = {}
        self._last_session_key: tuple | None = None
        self._roster: list[str] = []
        self._roster_key: tuple | None = None

    def attach(self, dispatcher: PacketDispatcher) -> None:
        dispatcher.subscribe(self.handle, self._ids)

    # ---- helpers ---------------------------------------------------------
    def _due(self, key: str, interval: float) -> bool:
        now = time.monotonic()
        if now - self._last.get(key, -1e9) >= interval:
            self._last[key] = now
            return True
        return False

    def _car(self, idx: int) -> str:
        if 0 <= idx < len(self._roster) and self._roster[idx]:
            return f"{idx}:{self._roster[idx]}"
        return str(idx)

    @staticmethod
    def _player(packet: Packet) -> int | None:
        idx = packet.header.player_car_index
        return idx if idx < MAX_CARS else None

    def handle(self, packet: Packet) -> None:
        method = getattr(self, f"_on_{packet.packet_id.name.lower()}", None)
        if method:
            method(packet)

    # ---- per-packet output ----------------------------------------------
    def _on_session(self, p: Packet) -> None:
        s = p.body
        key = (p.header.session_uid, s.track_id, s.session_type)
        changed = key != self._last_session_key
        due = self._due("session", 10.0)  # always evaluate so the timer restarts on change
        if not (changed or due):
            return
        self._last_session_key = key
        self._out(
            f"SESSION   {lookup(TRACKS, s.track_id)} | {lookup(SESSION_TYPES, s.session_type)}"
            f" | {lookup(WEATHER, s.weather)} air {s.air_temp_c}C track {s.track_temp_c}C"
            f" | laps {s.total_laps} | left {s.session_time_left_s}s"
            f" | pit limit {s.pit_speed_limit_kph} | {lookup(SAFETY_CAR, s.safety_car_status)}"
            f" | uid {p.header.session_uid:#x} | game v{p.header.game_major_version}."
            f"{p.header.game_minor_version:02d}")

    def _on_lap_data(self, p: Packet) -> None:
        i = self._player(p)
        if i is None or not self._due("lap", self._interval):
            return
        d = p.body.cars[i]
        self._out(
            f"LAP       car {i} | P{d.position} | lap {d.lap_number} S{d.sector + 1}"
            f" | cur {fmt_ms(d.current_lap_ms)} | last {fmt_ms(d.last_lap_ms)}"
            f" | {d.lap_distance_m:7.0f}m | {lookup(DRIVER_STATUS, d.driver_status)}"
            f" | {lookup(PIT_STATUS, d.pit_status)} | pits {d.num_pit_stops}"
            f" | pen {d.penalties_s}s | {'INVALID' if d.current_lap_invalid else 'valid'}"
            f" | grid {d.grid_position} result {lookup(RESULT_STATUS, d.result_status)}")

    def _on_car_telemetry(self, p: Packet) -> None:
        i = self._player(p)
        if i is None or not self._due("telemetry", self._interval):
            return
        t = p.body.cars[i]
        self._out(
            f"TELEMETRY car {i} | {t.speed_kph:3d} km/h | gear {_gear(t.gear)}"
            f" | {t.engine_rpm:5d} rpm | thr {t.throttle * 100:3.0f}% brk {t.brake * 100:3.0f}%"
            f" | steer {t.steer:+.2f} | DRS {'on' if t.drs else 'off'}"
            f" | tyre surf C: {_wheels(t.tyres_surface_temp_c)}"
            f" | psi: {_wheels(t.tyres_pressure_psi, '{:.1f}')}")

    def _on_car_status(self, p: Packet) -> None:
        i = self._player(p)
        if i is None or not self._due("status", self._interval * 2):
            return
        c = p.body.cars[i]
        self._out(
            f"STATUS    car {i} | fuel {c.fuel_in_tank:.2f}/{c.fuel_capacity:.0f}"
            f" ({c.fuel_remaining_laps:.1f} laps) | mix {lookup(FUEL_MIX, c.fuel_mix)}"
            f" | tyres {lookup(VISUAL_COMPOUND, c.visual_tyre_compound)}"
            f"/{lookup(ACTUAL_COMPOUND, c.actual_tyre_compound)} age {c.tyres_age_laps}L"
            f" | ERS {c.ers_store_energy_j / 1e6:.2f}MJ {lookup(ERS_MODE, c.ers_deploy_mode)}"
            f" | DRS {'avail' if c.drs_allowed else 'no'}"
            f" | flag {lookup(FIA_FLAGS, c.fia_flag)}"
            f" | limiter {'on' if c.pit_limiter_on else 'off'}")

    def _on_car_damage(self, p: Packet) -> None:
        i = self._player(p)
        if i is None or not self._due("damage", 5.0):
            return
        d = p.body.cars[i]
        self._out(
            f"DAMAGE    car {i} | tyre wear %: {_wheels(d.tyres_wear_pct, '{:.0f}')}"
            f" | wings FL {d.front_left_wing_pct} FR {d.front_right_wing_pct}"
            f" R {d.rear_wing_pct} | floor {d.floor_pct} | engine {d.engine_pct}"
            f" gearbox {d.gearbox_pct}")

    def _on_event(self, p: Packet) -> None:
        e = p.body
        if e.code in self._ignore_events:
            return
        if e.code == "OVTK" and not self._all_overtakes:
            # The game reports every position change between any two cars; only
            # show the ones that involve your own car.
            me = p.header.player_car_index
            if me not in (e.details["overtaking_vehicle_idx"],
                          e.details["being_overtaken_vehicle_idx"]):
                return
        parts = []
        for k, v in e.details.items():
            if k.endswith("idx") and isinstance(v, int) and v < MAX_CARS:
                v = self._car(v)
            elif isinstance(v, float):
                v = f"{v:.3f}"
            parts.append(f"{k}={v}")
        self._out(f"EVENT     [{e.code}] {EVENT_NAMES.get(e.code, 'Unknown event')}"
                  + (f" | {' '.join(parts)}" if parts else ""))

    def _on_participants(self, p: Packet) -> None:
        b = p.body
        active = b.participants[: b.num_active_cars]
        key = tuple((x.name, x.team_id, x.race_number) for x in active)
        if key == self._roster_key:
            return
        self._roster_key = key
        self._roster = [x.name for x in b.participants]
        me = p.header.player_car_index
        self._out(f"PLAYERS   {b.num_active_cars} active cars")
        for idx, x in enumerate(active):
            self._out(f"  {idx:2d} #{x.race_number:<3d} {x.name:<20.20} "
                      f"{lookup(TEAMS, x.team_id):<13} "
                      f"{'AI' if x.ai_controlled else 'human':<5} "
                      f"{lookup(PLATFORMS, x.platform)}"
                      f"{'   <- you' if idx == me else ''}")

    def _on_session_history(self, p: Packet) -> None:
        h = p.body
        if h.car_idx != p.header.player_car_index or not self._due("history", 10.0):
            return
        best = (h.laps[h.best_lap_num - 1].lap_time_ms
                if 0 < h.best_lap_num <= len(h.laps) else 0)
        self._out(f"HISTORY   car {h.car_idx} | laps {h.num_laps} | best lap "
                  f"#{h.best_lap_num} {fmt_ms(best)} | tyre stints {h.num_tyre_stints}")

    def _on_tyre_sets(self, p: Packet) -> None:
        t = p.body
        if t.car_idx != p.header.player_car_index or not self._due("tyres", 15.0):
            return
        avail = sum(1 for s in t.sets if s.available)
        if 0 <= t.fitted_idx < len(t.sets):
            f = t.sets[t.fitted_idx]
            fitted = (f"fitted set #{t.fitted_idx} {lookup(VISUAL_COMPOUND, f.visual_compound)}"
                      f"/{lookup(ACTUAL_COMPOUND, f.actual_compound)} wear {f.wear_pct}%"
                      f" life left {f.life_span_laps}L")
        else:
            fitted = "no fitted set reported"
        self._out(f"TYRESETS  car {t.car_idx} | {fitted} | {avail} sets available")

    def _on_final_classification(self, p: Packet) -> None:
        b = p.body
        self._out(f"FINAL     classification ({b.num_cars} cars)")
        for e in sorted(b.entries[: b.num_cars], key=lambda x: x.position or 99):
            idx = b.entries.index(e)
            self._out(f"  P{e.position:<2d} {self._car(idx):<24.24} laps {e.num_laps:<3d} "
                      f"best {fmt_ms(e.best_lap_ms)} pts {e.points} pits {e.num_pit_stops} "
                      f"{lookup(RESULT_STATUS, e.result_status)}")


class StatePrinter:
    """Prints Stage 2 race-state changes (flags, rules, DRS, penalties...)."""

    def __init__(self, show_snapshots: bool = True,
                 out: Callable[[str], None] | None = None) -> None:
        self._snapshots = show_snapshots
        self._out = out or (lambda s: print(s, flush=True))

    def attach(self, tracker) -> None:
        tracker.subscribe(self.handle)

    def handle(self, change) -> None:
        if change.kind == "snapshot":
            if self._snapshots:
                self._out(f"STATE     {change.detail}")
            return
        if change.kind in ("penalty", "penalty_other", "retirement", "disqualification",
                           "collision"):
            tag = "INCIDENT"
        elif change.kind in ("yellow_zones", "player_flag", "red_flag", "chequered_flag",
                             "safety_car_status", "safety_car_event"):
            tag = "FLAG"
        else:
            tag = "STATE"
        self._out(f"{tag:<9} {change.detail}")
        for line in change.data.get("lines", ()):
            self._out(f"            {line}")


class EngineerPrinter:
    """Prints the 15-second engineer's output.

    `ENGINEER` lines are the text that will later be spoken. `ANALYSIS` lines
    show what was measured each check (for you; never spoken).
    Optionally appends the spoken lines to a text file for the later TTS stage.
    """

    def __init__(self, show_analysis: bool = True, log_path: str | None = None,
                 out: Callable[[str], None] | None = None) -> None:
        self._analysis = show_analysis
        self._out = out or (lambda s: print(s, flush=True))
        self._file = open(log_path, "a", encoding="utf-8") if log_path else None

    def attach(self, engineer) -> None:
        engineer.subscribe(self.handle)

    def handle(self, report) -> None:
        if self._analysis:
            self._out(f"ANALYSIS  [{report.session_time:6.1f}s] {report.summary}")
        for line in report.lines:
            self._out(f"ENGINEER  {line}")
            if self._file:
                self._file.write(f"{report.session_time:.1f}\t{line}\n")
        if self._file and report.lines:
            self._file.flush()

    def close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None
