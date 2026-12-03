"""On-demand radio (Stage 4): ask the engineer a question, get a short spoken-style answer.

    radio = Radio(tracker)            # attach AFTER the tracker
    radio.attach(dispatcher)
    radio.ask("what's the gap to the driver behind?")
    -> "Gap to Tsunoda behind is 0.899 seconds, they have DRS."

Questions are matched with plain keyword rules (no AI, no guessing): if a
question is not understood the engineer says so and lists what it can answer.
`ask()` takes text and returns text. Typing in the terminal is one way to feed
it (RadioConsole); a later stage can feed it from speech recognition and send
the answer to text-to-speech without changing this file.

Honesty rules: the radio only states what the telemetry shows. "They have DRS"
means the car behind is within 1 second and race control has DRS enabled; the
game does not say whether the other driver actually pressed the button.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, TextIO

from .dispatcher import PacketDispatcher
from .engineer import RACE_SESSION_TYPES, WHEELS, speakable_name
from .protocol import (
    FIA_FLAGS, MAX_CARS, SAFETY_CAR, VISUAL_COMPOUND, WEATHER, Packet, PacketId, lookup,
)

log = logging.getLogger("f1engineer.radio")

RESULT_ACTIVE = 2
DRS_RANGE_S = 1.0

HELP_TEXT = ("You can ask about: the gap behind or ahead, the gap to the leader or to a driver by "
             "name, who is behind or ahead, your position, when to box, tyres, fuel, lap times, which lap it is, "
             "penalties, flags and safety car, weather, DRS, and your top speed.")


def _secs(x: float) -> str:
    return f"{x:.3f} seconds"


def _lap_time(ms: int) -> str:
    minutes, rem = divmod(ms, 60_000)
    return f"{minutes}:{rem / 1000:06.3f}"


def _normalise(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split())


@dataclass(frozen=True)
class RadioSnapshot:
    """A consistent copy of everything the radio knows (used by the dashboard)."""
    me: int
    cars: tuple                 # LapData for every car
    status: object | None       # your CarStatus
    all_status: tuple           # CarStatus for every car (others may be blank)
    damage: object | None
    telemetry: object | None
    best_lap_ms: int
    top_speed: int
    teams: tuple[int, ...]
    age_s: float                # seconds since the last packet


class Radio:
    def __init__(self, tracker, advisor=None) -> None:
        self.tracker = tracker
        self.advisor = advisor           # the pit-wall strategist, if switched on
        self._lock = threading.Lock()
        self._uid: int | None = None
        self._teams: tuple[int, ...] = ()
        self._last_update = 0.0
        self._reset(None)

    def _reset(self, uid: int | None) -> None:
        self._uid = uid
        self._me: int | None = None
        self._cars = None            # latest tuple of LapData for every car
        self._status = None          # player's CarStatus
        self._all_status: tuple = ()
        self._damage = None          # player's CarDamage
        self._telemetry = None       # player's CarTelemetry
        self._best_lap_ms = 0
        self._top_speed = 0

    # ---- feeding ----------------------------------------------------------
    def attach(self, dispatcher: PacketDispatcher) -> None:
        dispatcher.subscribe(self.handle, (PacketId.LAP_DATA, PacketId.CAR_STATUS,
                                           PacketId.CAR_DAMAGE, PacketId.CAR_TELEMETRY,
                                           PacketId.SESSION_HISTORY, PacketId.PARTICIPANTS))

    def handle(self, packet: Packet) -> None:
        h = packet.header
        with self._lock:
            if h.session_uid != self._uid:
                self._reset(h.session_uid)
            me = h.player_car_index
            self._me = me if me < MAX_CARS else None
            if self._me is None:
                return
            self._last_update = time.monotonic()
            pid, b = packet.packet_id, packet.body
            if pid == PacketId.LAP_DATA:
                self._cars = b.cars
            elif pid == PacketId.PARTICIPANTS:
                self._teams = tuple(x.team_id for x in b.participants)
            elif pid == PacketId.CAR_STATUS:
                self._all_status = b.cars
                self._status = b.cars[self._me]
            elif pid == PacketId.CAR_DAMAGE:
                self._damage = b.cars[self._me]
            elif pid == PacketId.CAR_TELEMETRY:
                self._telemetry = t = b.cars[self._me]
                self._top_speed = max(self._top_speed, t.speed_kph)
            elif pid == PacketId.SESSION_HISTORY and b.car_idx == self._me:
                if 0 < b.best_lap_num <= len(b.laps):
                    self._best_lap_ms = b.laps[b.best_lap_num - 1].lap_time_ms

    def snapshot(self) -> RadioSnapshot | None:
        """Everything known right now, or None before any data has arrived."""
        with self._lock:
            if self._cars is None or self._me is None:
                return None
            return RadioSnapshot(self._me, self._cars, self._status, self._all_status,
                                 self._damage, self._telemetry, self._best_lap_ms,
                                 self._top_speed, self._teams,
                                 time.monotonic() - self._last_update)

    # ---- helpers ----------------------------------------------------------
    def _name(self, idx: int) -> str:
        names = self.tracker.state.names
        if 0 <= idx < len(names) and names[idx]:
            return speakable_name(names[idx])
        return f"car {idx}"

    def _by_position(self, pos: int):
        """(index, LapData) of the active car in a race position, or None."""
        if not self._cars or pos < 1:
            return None
        for idx, c in enumerate(self._cars):
            if c.position == pos and c.result_status == RESULT_ACTIVE:
                return idx, c
        return None

    def _is_race(self) -> bool:
        return self.tracker.state.session_type in RACE_SESSION_TYPES

    def _drs_clause(self, gap_s: float) -> str:
        st = self.tracker.state
        if not self._is_race():
            return ""
        enabled = st.drs_race_control is not False and st.safety_car_status == 0 and not st.red_flag
        return ", they have DRS" if (gap_s < DRS_RANGE_S and enabled) else ", no DRS"

    def _gap_between(self, my_pos: int, other_pos: int) -> float | None:
        """Seconds between two race positions by summing 'gap to car in front'; None if unreliable."""
        lo, hi = sorted((my_pos, other_pos))
        total = 0.0
        for pos in range(lo + 1, hi + 1):
            hit = self._by_position(pos)
            if hit is None or hit[1].pit_status != 0 or hit[1].delta_to_car_in_front_ms <= 0:
                return None
            total += hit[1].delta_to_car_in_front_ms / 1000.0
        return total

    def _mine(self):
        if self._cars is None or self._me is None:
            return None
        return self._cars[self._me]

    # ---- answers ----------------------------------------------------------
    def _gap_behind(self) -> str:
        me = self._mine()
        behind = self._by_position(me.position + 1)
        if behind is None:
            return "Nobody is behind you." if me.position > 0 else "I don't have your position yet."
        idx, c = behind
        name = self._name(idx)
        if c.pit_status != 0:
            return f"{name} is behind you but in the pits."
        gap = c.delta_to_car_in_front_ms / 1000.0
        if gap <= 0:
            return f"I don't have a gap to {name} yet."
        return f"Gap to {name} behind is {_secs(gap)}{self._drs_clause(gap)}."

    def _gap_ahead(self) -> str:
        me = self._mine()
        if me.position == 1:
            return "You are leading. Nobody is ahead."
        ahead = self._by_position(me.position - 1)
        gap = me.delta_to_car_in_front_ms / 1000.0
        if ahead is None or gap <= 0:
            return "I don't have a gap to the car ahead yet."
        return f"Gap to {self._name(ahead[0])} ahead is {_secs(gap)}."

    def _gap_leader(self) -> str:
        me = self._mine()
        if me.position == 1:
            return "You are the leader."
        gap = me.delta_to_leader_ms / 1000.0
        leader = self._by_position(1)
        if gap <= 0 or leader is None:
            return "I don't have the gap to the leader yet."
        return f"Gap to the leader, {self._name(leader[0])}, is {_secs(gap)}."

    def _gap_driver(self, idx: int) -> str:
        me, other = self._mine(), self._cars[idx]
        name = self._name(idx)
        if idx == self._me:
            return "That's you."
        if other.result_status != RESULT_ACTIVE or other.position < 1:
            return f"{name} is not running."
        gap = self._gap_between(me.position, other.position)
        if gap is None:
            return f"I can't give a reliable gap to {name} right now."
        side = "ahead" if other.position < me.position else "behind"
        extra = self._drs_clause(gap) if side == "behind" else ""
        return f"Gap to {name} {side} is {_secs(gap)}{extra}."

    def _who(self, ahead: bool) -> str:
        me = self._mine()
        hit = self._by_position(me.position + (-1 if ahead else 1))
        if hit is None:
            return "Nobody is ahead of you." if ahead else "Nobody is behind you."
        where = "ahead of you" if ahead else "behind you"
        return f"{self._name(hit[0])} is {where} in P{hit[1].position}."

    def _position(self) -> str:
        me = self._mine()
        running = sum(1 for c in self._cars if c.position > 0 and c.result_status == RESULT_ACTIVE)
        if me.position < 1:
            return "I don't have your position yet."
        return f"You are P{me.position}" + (f" of {running}." if running >= me.position else ".")

    def _tyres(self) -> str:
        if self._damage is None:
            return "I don't have tyre data yet."
        w = self._damage.tyres_wear_pct
        avg = sum(w) / 4
        worst = max(range(4), key=lambda i: w[i])
        text = f"Tyre wear is averaging {avg:.0f} percent, {WHEELS[worst]} is the worst at {w[worst]:.0f}."
        if self._status is not None:
            text += (f" You are on the {lookup(VISUAL_COMPOUND, self._status.visual_tyre_compound).lower()}"
                     f" compound, {self._status.tyres_age_laps} laps old.")
        return text

    def _fuel(self) -> str:
        if self._status is None:
            return "I don't have fuel data yet."
        s = self._status
        return f"Fuel is {s.fuel_in_tank:.1f} kilograms, about {s.fuel_remaining_laps:.1f} laps of fuel."

    def _laps(self) -> str:
        me = self._mine()
        parts = []
        if me.last_lap_ms > 0:
            parts.append(f"Last lap was {_lap_time(me.last_lap_ms)}.")
        if self._best_lap_ms > 0:
            parts.append(f"Your best is {_lap_time(self._best_lap_ms)}.")
        return " ".join(parts) or "No completed lap yet."

    def _which_lap(self) -> str:
        me, total = self._mine(), self.tracker.state.total_laps
        if me.lap_number < 1:
            return "I don't have the lap number yet."
        if total > 0 and self._is_race():
            return f"Lap {me.lap_number} of {total}, {max(0, total - me.lap_number)} to go after this one."
        return f"You are on lap {me.lap_number}."

    def _penalties(self) -> str:
        me = self._mine()
        parts = [f"You have {me.penalties_s} seconds of penalties." if me.penalties_s else
                 "No time penalties."]
        if me.total_warnings:
            parts.append(f"{me.total_warnings} warnings, {me.corner_cutting_warnings} for corner cutting.")
        if me.unserved_drive_through or me.unserved_stop_go:
            parts.append(f"Unserved: {me.unserved_drive_through} drive-through, "
                         f"{me.unserved_stop_go} stop-go.")
        return " ".join(parts)

    def _flags(self) -> str:
        st = self.tracker.state
        parts = []
        if st.red_flag:
            parts.append("Red flag.")
        sc = st.safety_car_status
        if sc:
            parts.append({1: "The safety car is out.", 2: "Virtual safety car.",
                          3: "Formation lap."}.get(sc, f"{lookup(SAFETY_CAR, sc)}."))
        flag = st.player.fia_flag
        if flag > 0:
            parts.append(f"{lookup(FIA_FLAGS, flag).capitalize()} flag at your car.")
        yellows = st.yellow_zone_indices
        if yellows:
            parts.append("Yellow flags on track.")
        return " ".join(parts) or "Green flag. No safety car."

    def _weather(self) -> str:
        st = self.tracker.state
        return (f"{lookup(WEATHER, st.weather).capitalize()}. Air {st.air_temp_c} degrees, "
                f"track {st.track_temp_c} degrees.")

    def _speed(self) -> str:
        if self._telemetry is None:
            return "I don't have speed data yet."
        return (f"You are doing {self._telemetry.speed_kph} kilometres per hour. "
                f"Top speed this session is {self._top_speed}.")

    def _drs(self) -> str:
        st = self.tracker.state
        if st.drs_race_control is False:
            return "DRS is disabled by race control."
        if self._status is None:
            return "I don't have DRS data yet."
        return "DRS is available." if self._status.drs_allowed else "DRS is not available right now."

    # ---- question understanding ------------------------------------------
    def _find_driver(self, q: str) -> int | None:
        for idx, raw in enumerate(self.tracker.state.names):
            name = _normalise(raw)
            if len(name) >= 3 and re.search(rf"\b{re.escape(name)}\b", q):
                return idx
        return None

    def ask(self, question: str) -> str:
        q = _normalise(question)
        if not q:
            return "Say again?"
        if re.search(r"\b(help|what can i ask|commands|what can you)\b", q):
            return HELP_TEXT
        with self._lock:
            if self._mine() is None:
                return "No data yet. Is the game sending telemetry?"
            try:
                return self._answer(q)
            except Exception:  # noqa: BLE001 - the radio must never crash the receiver
                log.exception("radio failed on %r", question)
                return "Sorry, I couldn't work that out."

    def _answer(self, q: str) -> str:
        has = lambda pat: re.search(pat, q) is not None  # noqa: E731
        if has(r"\bgap\b|\bhow far\b|\binterval\b|\bhow close\b|\bdelta\b"):
            if has(r"\bleader\b|\bfirst\b|\bp1\b"):
                return self._gap_leader()
            driver = self._find_driver(q)
            if driver is not None:
                return self._gap_driver(driver)
            behind = has(r"\bbehind\b|\bback\b|\bchasing\b|\bchaser\b|\brear\b|\bmirror")
            ahead = has(r"\bahead\b|\bfront\b|\bin front\b|\bcar in front\b")
            if behind and not ahead:
                return self._gap_behind()
            if ahead and not behind:
                return self._gap_ahead()
            return self._gap_ahead() + " " + self._gap_behind()
        if has(r"\bwho\b|\bwho s\b|\bwhos\b"):
            if has(r"\bbehind\b|\bchasing\b|\bback\b"):
                return self._who(ahead=False)
            if has(r"\bahead\b|\bfront\b"):
                return self._who(ahead=True)
        if has(r"\bbox\b|\bpit\b|\bpits\b|\bpitting\b|\bstrategy\b"):
            return (self.advisor.advice_text() if self.advisor is not None
                    else "Box calls are switched off.")
        if has(r"\bposition\b|\bwhere am i\b|\bwhat place\b|\bwhat p\b|\bam i p"):
            return self._position()
        if has(r"\btyres?\b|\btires?\b|\brubber\b|\bdeg\b|\bwear\b|\bcompound\b"):
            return self._tyres()
        if has(r"\bfuel\b|\bpetrol\b"):
            return self._fuel()
        if has(r"\blaps? time\b|\blast lap\b|\bbest lap\b|\bfastest\b|\bpace\b"):
            return self._laps()
        if has(r"\bwhich lap\b|\bwhat lap\b|\bhow many laps\b|\blaps? (left|remaining|to go)\b"):
            return self._which_lap()
        if has(r"\bpenalt|\bwarning|\btrack limits\b"):
            return self._penalties()
        if has(r"\bflags?\b|\bsafety car\b|\bvsc\b|\byellow\b|\bred flag\b"):
            return self._flags()
        if has(r"\bweather\b|\brain\b|\btemp|\bhot\b"):
            return self._weather()
        if has(r"\bdrs\b"):
            return self._drs()
        if has(r"\btop speed\b|\bhow fast\b|\bspeed\b"):
            return self._speed()
        return "Say again, I didn't get that. " + HELP_TEXT


class RadioConsole:
    """Reads typed questions from a text stream (the terminal) on a background thread."""

    def __init__(self, radio: Radio, stream: TextIO,
                 out: Callable[[str], None] | None = None, log_path: str | None = None) -> None:
        self._radio, self._stream = radio, stream
        self._out = out or (lambda s: print(s, flush=True))
        self._file = open(log_path, "a", encoding="utf-8") if log_path else None
        self._thread: threading.Thread | None = None
        self.on_answer: Callable[[str, str], None] | None = None   # single hook (kept for compatibility)
        self._hooks: list[Callable[[str, str], None]] = []

    def add_answer_hook(self, fn: Callable[[str, str], None]) -> None:
        """Call fn(question, answer) after every answer (speak it, show it on the dashboard...)."""
        self._hooks.append(fn)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="radio-console", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while True:
            try:
                line = self._stream.readline()
            except (OSError, ValueError):
                return
            if not line:                       # end of input (e.g. no keyboard attached)
                return
            if line.strip():
                self.ask(line.strip())

    def ask(self, question: str) -> str:
        answer = self._radio.ask(question)
        self._out(f"RADIO     you: {question}")
        self._out(f"RADIO     engineer: {answer}")
        if self._file:
            self._file.write(f"Q\t{question}\nA\t{answer}\n")
            self._file.flush()
        for hook in ([self.on_answer] if self.on_answer else []) + self._hooks:
            try:
                hook(question, answer)
            except Exception:  # noqa: BLE001 - a speech/display problem must not break the radio
                log.exception("answer hook failed")
        return answer

    def close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None
