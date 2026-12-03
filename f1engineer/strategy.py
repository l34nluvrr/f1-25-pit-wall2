"""The pit-wall strategist (Stage 14): tells you when to box.

It runs ALONGSIDE the 15-second engineer and never changes what that engineer says. Once per
finished lap it looks at three things about your own car and decides whether to call a stop:

  1. TYRE WEAR      worst wheel and average, in percent (Car Damage packet)
  2. LAP TIMES      your recent laps against your own best laps on this set of tyres,
                    corrected for the fuel you have burnt since the stint began
  3. SPEED          the engineer's own "top speed at full throttle is down N km/h" measure
                    (read from the engineer's history; this module does not re-measure it)

HOW IT DECIDES (all numbers are in BoxConfig, and are starting points, not game facts):
  points   wear     2 if the worst wheel >= 75 %, 1 if the average >= 60 %
           pace     2 if you are >= 1.0 s off your stint best, 1 if >= 0.5 s
           speed    1 if top speed is down >= 4 km/h
  WATCH    2 points         "tyres are starting to go, plan to box in about N laps"
  BOX      3+ points AND at least one strong signal (2 points), or the worst wheel >= 88 %,
           or it will be gone by next lap  ->  "Box, box"  (three weak signals only make a WATCH)
  ...but only if a stop pays off: no call in the last 2 laps, and not when you could finish
  without the tyres falling apart AND the time you would lose is less than a pit stop costs.

PACE IS JUDGED FAIRLY: only clean laps count (not lap 1, not in/out laps, not under a safety car
or red flag). Your lap time is corrected for fuel burn (default 0.03 s per kg lighter). Your pace
is the better of your last 2 clean laps, so one mistake or a bit of traffic cannot trigger a call.
A stint needs 4 clean laps before pace is used at all.

LIMITS (not verified against real races yet, so watch the first few):
  * Races and sprints only, on slick tyres only (soft, medium, hard). Wet tyres wear differently.
  * Wear is only reliable for your own car. The thresholds are tuned by feel, not measured.
  * It cannot see traffic, the undercut, what rivals are doing, or a safety car coming. It tells you
    when YOUR TYRES say it is time; you still decide.
  * The call comes as you start the lap after the one that showed the problem.
"""
from __future__ import annotations

import logging
import math
import statistics
import threading
from dataclasses import dataclass, field
from typing import Callable

from .dispatcher import PacketDispatcher
from .engineer import RACE_SESSION_TYPES, WHEELS, _num
from .protocol import MAX_CARS, VISUAL_COMPOUND, Packet, PacketId, lookup

log = logging.getLogger("f1engineer.strategy")

SLICK_VISUAL = (16, 17, 18)         # soft, medium, hard
WATCH, BOX = 1, 2


@dataclass
class BoxConfig:
    races_only: bool = True
    wear_watch_pct: float = 60.0        # average wear that is worth a point
    wear_box_pct: float = 75.0          # worst wheel that is worth two points
    wear_critical_pct: float = 88.0     # worst wheel that is a box call on its own
    pace_watch_s: float = 0.5
    pace_box_s: float = 1.0
    speed_drop_kph: float = 4.0
    pit_loss_s: float = 22.0            # what a stop costs; stay out if the tyres cost less than this
    min_laps_left_to_stop: int = 3      # no point stopping with fewer laps than this to go
    fuel_s_per_kg: float = 0.03         # a lighter car is faster by about this much per kg
    min_clean_laps: int = 4             # clean laps needed in a stint before pace is judged
    recent_laps: int = 2
    outlier_s: float = 5.0              # a lap this much slower than the best is traffic or an error
    box_repeat_laps: int = 2            # repeat an unanswered box call every this many laps...
    max_box_calls: int = 3              # ...at most this many times per stint
    fresh_drop_pct: float = 15.0        # wear falling by this much means new tyres


@dataclass(frozen=True, slots=True)
class BoxCall:
    level: int                          # 1 = watch, 2 = box
    text: str
    lap: int
    data: dict = field(default_factory=dict)


@dataclass(slots=True)
class LapRecord:
    lap: int
    time_s: float
    corrected_s: float
    clean: bool
    wear_avg: float | None
    wear_worst: float | None


def _slope(values: list[float]) -> float:
    """Least-squares slope per step (0 if fewer than 3 values)."""
    n = len(values)
    if n < 3:
        return 0.0
    mx, my = (n - 1) / 2, sum(values) / n
    den = sum((i - mx) ** 2 for i in range(n))
    return sum((i - mx) * (v - my) for i, v in enumerate(values)) / den


def _join(parts: list[str]) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


class PitAdvisor:
    def __init__(self, tracker, engineer=None, config: BoxConfig | None = None) -> None:
        self.tracker = tracker
        self.engineer = engineer            # optional: its history supplies the speed drop
        self.cfg = config or BoxConfig()
        self._subs: list[Callable[[BoxCall], None]] = []
        self._lock = threading.RLock()
        self.subscriber_errors = 0
        self._uid: int | None = None
        self._last_time = -1.0
        self._reset_session()

    # ---- state -----------------------------------------------------------
    def _reset_session(self) -> None:
        self._lap: int | None = None
        self._lap_dirty = True
        self._num_stops = 0
        self._prev_last_ms = 0
        self._pending: tuple[int, bool, float] | None = None   # (lap finished, dirty, give-up time)
        self._fuel: float | None = None
        self._age = 0
        self._visual = 0
        self._wear: tuple[float, ...] | None = None
        self._new_stint()

    def _new_stint(self) -> None:
        self._stint: list[LapRecord] = []
        self._fuel0: float | None = None
        self._announced = 0
        self._last_call_lap = -99
        self._box_calls = 0
        self._current: BoxCall | None = None
        self._last_eval: dict = {}

    def subscribe(self, callback: Callable[[BoxCall], None]) -> None:
        self._subs.append(callback)

    def attach(self, dispatcher: PacketDispatcher) -> None:
        """Attach AFTER the tracker (and the engineer) so their state is already current."""
        dispatcher.subscribe(self.handle, (PacketId.LAP_DATA, PacketId.CAR_STATUS, PacketId.CAR_DAMAGE))

    # ---- what the dashboard and radio read -------------------------------
    def current(self) -> dict | None:
        """The standing advice (shown as a banner), or None."""
        with self._lock:
            c = self._current
            return None if c is None else {"level": c.level, "text": c.text, "lap": c.lap}

    def advice_text(self) -> str:
        """Plain-English answer to 'when should I box?'."""
        with self._lock:
            st = self.tracker.state
            if self.cfg.races_only and st.session_type not in RACE_SESSION_TYPES:
                return "I only give box calls in races and sprints."
            if self._visual and self._visual not in SLICK_VISUAL:
                return "I only judge dry tyres, so this one is up to you."
            if self._current is not None:
                return self._current.text
            ev = self._last_eval
            if not ev:
                return "I need a few more laps on these tyres before I can judge them."
            bits = [f"average wear is {_num(ev['avg'], 0)} percent"] if ev.get("avg") is not None else []
            if ev.get("worst") is not None and ev.get("avg") is not None and ev["worst"] - ev["avg"] >= 3:
                bits[-1] += f", worst wheel {_num(ev['worst'], 0)}"
            loss = ev.get("loss")
            if loss is None:
                bits.append("I am still building your pace baseline")
            elif loss < 0.3:
                bits.append("your lap times are holding up")
            else:
                bits.append(f"you are {_num(loss, 1)} seconds off your best")
            return "No need to box yet. " + _join(bits).capitalize() + "."

    # ---- packets ---------------------------------------------------------
    def handle(self, packet: Packet) -> None:
        h = packet.header
        me = h.player_car_index
        if me >= MAX_CARS:
            return
        calls: list[BoxCall] = []
        with self._lock:
            if h.session_uid != self._uid or h.session_time < self._last_time - 5.0:
                self._uid = h.session_uid
                self._reset_session()
            self._last_time = h.session_time
            pid = packet.packet_id
            if pid == PacketId.CAR_STATUS:
                s = packet.body.cars[me]
                self._fuel, self._age, self._visual = s.fuel_in_tank, s.tyres_age_laps, s.visual_tyre_compound
            elif pid == PacketId.CAR_DAMAGE:
                self._on_damage(packet.body.cars[me].tyres_wear_pct)
            elif pid == PacketId.LAP_DATA:
                call = self._on_lap(packet.body.cars[me], h.session_time)
                if call:
                    calls.append(call)
        for call in calls:                      # outside the lock: a slow listener must not block packets
            for cb in self._subs:
                try:
                    cb(call)
                except Exception:  # noqa: BLE001 - a bad listener must not stop the strategist
                    self.subscriber_errors += 1
                    if self.subscriber_errors <= 3:
                        log.exception("box-call subscriber %r failed", cb)

    def _on_damage(self, wear: tuple[float, ...]) -> None:
        if len(wear) != 4:
            return
        if self._wear is not None and self._stint:
            last = self._stint[-1].wear_avg
            if last is not None and sum(wear) / 4 <= last - self.cfg.fresh_drop_pct:
                self._new_stint()               # wear fell a long way: new tyres
        self._wear = tuple(wear)

    def _on_lap(self, mine, now: float) -> BoxCall | None:
        st = self.tracker.state
        if mine.lap_number <= 0:
            return None
        if self._lap is None:                                   # first packet we see
            self._lap, self._num_stops = mine.lap_number, mine.num_pit_stops
            self._prev_last_ms, self._lap_dirty = mine.last_lap_ms, True
            return None
        if mine.num_pit_stops > self._num_stops:                # you have stopped: new stint
            self._num_stops = mine.num_pit_stops
            self._new_stint()
        if mine.lap_number > self._lap:                         # a lap has just finished
            self._pending = (self._lap, self._lap_dirty, now + 3.0)
            self._lap, self._lap_dirty = mine.lap_number, False
        elif mine.lap_number < self._lap:                       # flashback or restart
            self._lap, self._lap_dirty, self._pending = mine.lap_number, True, None
            self._prev_last_ms = mine.last_lap_ms
        if (mine.pit_status != 0 or st.safety_car_status in (1, 2) or st.red_flag
                or mine.lap_number <= 1):
            self._lap_dirty = True
        call = None
        if self._pending is not None:
            lap, dirty, give_up = self._pending
            if mine.last_lap_ms and mine.last_lap_ms != self._prev_last_ms:
                self._pending, self._prev_last_ms = None, mine.last_lap_ms
                call = self._finish_lap(lap, mine.last_lap_ms / 1000.0, dirty)
            elif now >= give_up:                                # same time to the millisecond as the lap before
                self._pending = None
                if mine.last_lap_ms:
                    call = self._finish_lap(lap, mine.last_lap_ms / 1000.0, dirty)
        elif mine.last_lap_ms:
            self._prev_last_ms = mine.last_lap_ms
        return call

    # ---- one finished lap ------------------------------------------------
    def _finish_lap(self, lap: int, time_s: float, dirty: bool) -> BoxCall | None:
        cfg = self.cfg
        if self._fuel is not None and self._fuel0 is None:
            self._fuel0 = self._fuel
        corrected = time_s
        if self._fuel is not None and self._fuel0 is not None:
            corrected += cfg.fuel_s_per_kg * (self._fuel0 - self._fuel)
        w = self._wear
        self._stint.append(LapRecord(lap, time_s, corrected, not dirty and lap > 1,
                                     sum(w) / 4 if w else None, max(w) if w else None))
        del self._stint[:-40]
        return self._evaluate(lap)

    def _applicable(self) -> bool:
        st = self.tracker.state
        if self.cfg.races_only and st.session_type not in RACE_SESSION_TYPES:
            return False
        if self._visual and self._visual not in SLICK_VISUAL:
            return False
        return st.safety_car_status not in (1, 2) and not st.red_flag

    def _speed_drop(self) -> float | None:
        eng = self.engineer
        if eng is None or not eng.history:
            return None
        return eng.history[-1].get("speed_drop")

    def _evaluate(self, lap: int) -> BoxCall | None:
        cfg, st = self.cfg, self.tracker.state
        if not self._applicable():
            self._current = None
            return None
        # ---- the three signals ----
        clean = [r for r in self._stint if r.clean]
        loss = deg = None
        if len(clean) >= cfg.min_clean_laps:
            best = min(r.corrected_s for r in clean)
            pool = sorted(r.corrected_s for r in clean if r.corrected_s <= best + cfg.outlier_s)
            ref = statistics.mean(pool[:2])
            recent = [r.corrected_s for r in clean[-cfg.recent_laps:]]
            loss = max(0.0, min(recent) - ref)
            deg = max(0.0, _slope([r.corrected_s for r in clean[-5:]]))
        w = self._wear
        avg, worst = (sum(w) / 4, max(w)) if w else (None, None)
        worst_i = max(range(4), key=lambda i: w[i]) if w else 0
        rate = None
        sample = [r.wear_worst for r in self._stint[-4:] if r.wear_worst is not None]
        if len(sample) >= 2:
            rate = max(0.0, (sample[-1] - sample[0]) / (len(sample) - 1))
        speed = self._speed_drop()
        # ---- points ----
        points, strong, reasons = 0, False, []
        if worst is not None and worst >= cfg.wear_box_pct:
            points, strong = points + 2, True
            reasons.append(f"{WHEELS[worst_i]} is at {_num(worst, 0)} percent wear")
        elif avg is not None and avg >= cfg.wear_watch_pct:
            points += 1
            reasons.append(f"average wear is {_num(avg, 0)} percent")
        if loss is not None and loss >= cfg.pace_watch_s:
            if loss >= cfg.pace_box_s:
                points, strong = points + 2, True
            else:
                points += 1
            reasons.append(f"lap times are {_num(loss, 1)} seconds off your best")
        if speed is not None and speed >= cfg.speed_drop_kph:
            points += 1
            reasons.append(f"top speed is down {_num(speed, 0)} kilometres per hour")
        level = BOX if (points >= 3 and strong) else WATCH if points >= 2 else 0
        if worst is not None and (worst >= cfg.wear_critical_pct
                                  or (rate is not None and worst + rate >= 98.0)):
            level = BOX
            if not reasons:
                reasons.append(f"{WHEELS[worst_i]} is at {_num(worst, 0)} percent wear")
        # ---- is a stop worth it? ----
        laps_left = (st.total_laps - lap) if st.total_laps else None
        if level and laps_left is not None:
            if laps_left < cfg.min_laps_left_to_stop:
                level = 0
            else:
                gone = (rate is not None and worst is not None
                        and worst + rate * laps_left >= cfg.wear_critical_pct)
                exp_loss = laps_left * ((loss or 0.0) + 0.5 * (deg or 0.0) * laps_left)
                if not gone and exp_loss < cfg.pit_loss_s:
                    level = 0
        self._last_eval = {"avg": avg, "worst": worst, "loss": loss, "speed": speed,
                           "rate": rate, "points": points, "level": level, "laps_left": laps_left}
        if not level:
            self._current = None
            return None
        return self._call(level, lap, reasons, worst, rate, laps_left)

    # ---- wording and when to speak ---------------------------------------
    def _call(self, level: int, lap: int, reasons: list[str], worst, rate, laps_left) -> BoxCall:
        cfg = self.cfg
        why = (_join(reasons) or "the tyres are done")
        why = why[0].upper() + why[1:]
        if level == BOX:
            repeat = self._announced == BOX
            text = (f"{'Still no stop. ' if repeat else ''}Box, box. {why}. Box this lap.")
        else:
            plan = "Start thinking about your stop."
            if rate and worst is not None and rate > 0.5:
                n = max(1, math.ceil((cfg.wear_box_pct - worst) / rate))
                if n <= 6:
                    plan = f"Plan to box in about {n} lap{'s' if n != 1 else ''}."
            text = f"Tyres are starting to go. {why}. {plan}"
        call = BoxCall(level, text, lap, {"reasons": reasons, "worst": worst, "rate": rate,
                                          "laps_left": laps_left})
        self._current = call
        if level == BOX:
            if self._announced < BOX:
                self._announced, self._box_calls, self._last_call_lap = BOX, 1, lap
                return call
            if self._box_calls < cfg.max_box_calls and lap - self._last_call_lap >= cfg.box_repeat_laps:
                self._box_calls += 1
                self._last_call_lap = lap
                return call
            return None
        if self._announced < WATCH:
            self._announced, self._last_call_lap = WATCH, lap
            return call
        return None
