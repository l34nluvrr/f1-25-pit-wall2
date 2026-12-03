"""The 15-second engineer (Stage 3).

Every 15 seconds of *game* time it looks at what happened in that window and
decides whether anything is worth saying. It watches three things:

  1. Gap to the car BEHIND you   -> closing / growing / steady
  2. Average tyre wear           -> has it gone up since the last call?
  3. Top speed at full throttle  -> has it dropped compared with your earlier laps?

What it says is plain text (short sentences, numbers spelled the way a speech
engine likes them). Nothing is spoken yet: a later stage hands `EngineerReport.lines`
to a text-to-speech program.

Design notes (read these before trusting a number):

* Gap behind is DERIVED. The game only gives each car "gap to the car in front".
  The car behind you is the car in position+1, so its "gap to car in front" is
  the gap to you.
* Tyre wear is only reliable for your own car (other cars' damage data is blank
  when their telemetry setting is restricted).
* Top speed is NOT comparable between two random 15-second windows: the car is
  on a different part of the track each time. So top speed is compared at the
  SAME place on the track (50 m slices), full throttle only, against your own
  earlier laps, with DRS open and closed kept apart. It needs at least one earlier
  lap to build a baseline. Slipstream, wind, ERS charge and fuel load still move
  it by a few km/h, which is why the default threshold is 4 km/h.
* Nothing is said during a safety car, VSC, red flag or while you are in the pits.
"""
from __future__ import annotations

import logging
import statistics
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .dispatcher import PacketDispatcher
from .protocol import MAX_CARS, Packet, PacketId

log = logging.getLogger("f1engineer.engineer")

RACE_SESSION_TYPES = {15, 16, 17}
RESULT_ACTIVE = 2
WHEELS = ("rear left", "rear right", "front left", "front right")  # game order RL, RR, FL, FR


@dataclass
class EngineerConfig:
    interval_s: float = 15.0          # how often the engineer looks
    max_lines: int = 5                # hard cap on lines per check

    # gap behind
    gap_change_s: float = 0.25        # smallest change that counts as closing/growing...
    gap_change_pct: float = 0.08      # ...or this fraction of the previous gap, if larger
    drs_range_s: float = 1.0          # "in DRS range" threshold
    steady_repeat_s: float = 60.0     # how often "gap is steady" may be repeated
    gap_races_only: bool = True       # gap analysis only in Race / Sprint sessions
    gap_skip_lap_one: bool = False    # True = ignore the bunched-up first lap (off by default)

    # tyres
    tyre_step_pct: float = 3.0        # speak when average wear rose by this much
    tyre_levels: tuple[float, ...] = (50.0, 70.0, 85.0)   # always speak when crossing these
    tyre_fresh_drop_pct: float = 10.0 # wear falling by this much = new tyres
    tyre_first_min_pct: float = 0.0   # set to e.g. 2 to stay silent about brand-new tyres at the start

    # top speed at full throttle
    speed_drop_kph: float = 4.0
    speed_recover_kph: float = 2.0
    speed_worse_step_kph: float = 3.0 # speak again if the drop grew by this much
    speed_full_throttle: float = 0.99
    speed_slice_m: float = 50.0
    speed_min_slices: int = 3
    speed_min_baseline_laps: int = 1
    speed_baseline_laps: int = 5


@dataclass(frozen=True, slots=True)
class EngineerItem:
    topic: str            # "gap" | "tyres" | "speed"
    priority: int         # higher = more important; decides which lines survive the cap
    text: str
    data: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EngineerReport:
    session_time: float
    lines: tuple[str, ...]          # what to say (empty = nothing important changed)
    items: tuple[EngineerItem, ...]
    summary: str                    # one-line "what I measured", for the terminal
    paused: str | None = None       # reason the check was skipped, if it was


def speakable_name(name: str) -> str:
    """'VERSTAPPEN' -> 'Verstappen' (speech engines read all-caps names letter by letter)."""
    return name.title() if name and name.isupper() else name


def _num(x: float, places: int = 1) -> str:
    """Number as text without useless trailing zeros: 2.50 -> '2.5', 2.00 -> '2'."""
    s = f"{x:.{places}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


# --------------------------------------------------------------------------
# Monitors: pure logic, no packets, so they are easy to test.
# --------------------------------------------------------------------------
class GapMonitor:
    """Gap (seconds) to the car behind."""

    def __init__(self, cfg: EngineerConfig) -> None:
        self.cfg = cfg
        self._samples: list[tuple[int, float]] = []
        self._prev: tuple[int, float] | None = None     # (car idx, gap s) from the last window
        self._last_steady_t = -1e9

    def reset_baseline(self) -> None:
        self._prev = None

    def add(self, car_idx: int, gap_s: float) -> None:
        if gap_s > 0:
            self._samples.append((car_idx, gap_s))

    def evaluate(self, now: float, name_of: Callable[[int], str]
                 ) -> tuple[EngineerItem | None, dict]:
        samples, self._samples = self._samples, []
        if not samples:
            self._prev = None
            return None, {"gap_s": None}
        car = samples[-1][0]                                  # whoever is behind at the end
        gap = statistics.median(g for c, g in samples if c == car)
        name = name_of(car)
        meas = {"gap_s": gap, "car": car, "name": name}
        prev, self._prev = self._prev, (car, gap)
        cfg = self.cfg
        in_drs = gap < cfg.drs_range_s

        if prev is None:
            return None, meas | {"trend": "new"}              # first window: just a baseline
        if prev[0] != car:
            meas["trend"] = "new car"
            if gap < 5.0:
                return (EngineerItem("gap", 2, f"{name} is now behind you, {_num(gap, 2)} seconds back.",
                                     meas), meas)
            return None, meas

        change = gap - prev[1]
        meas["change_s"] = change
        threshold = max(cfg.gap_change_s, cfg.gap_change_pct * prev[1])
        if change <= -threshold:
            meas["trend"] = "closing"
            text = (f"Gap to {name} behind is closing, down from {_num(prev[1], 2)} "
                    f"to {_num(gap, 2)} seconds.")
            if in_drs:
                text += " Within DRS range."
            return EngineerItem("gap", 3 if in_drs else 2, text, meas), meas
        if change >= threshold:
            meas["trend"] = "growing"
            text = (f"Gap to {name} behind is growing, up from {_num(prev[1], 2)} "
                    f"to {_num(gap, 2)} seconds.")
            return EngineerItem("gap", 1, text, meas), meas
        meas["trend"] = "steady"
        if now - self._last_steady_t >= cfg.steady_repeat_s:
            self._last_steady_t = now
            text = f"Gap to {name} behind is steady at {_num(gap, 2)} seconds."
            return EngineerItem("gap", 2 if in_drs else 0, text, meas), meas
        return None, meas


class TyreMonitor:
    """Average tyre wear (percent) of your own car."""

    def __init__(self, cfg: EngineerConfig) -> None:
        self.cfg = cfg
        self._latest: tuple[float, ...] | None = None
        self._reported: float | None = None     # average at the last thing we said

    def add(self, wear: tuple[float, ...]) -> None:
        if len(wear) == 4:
            self._latest = tuple(wear)

    def evaluate(self) -> tuple[EngineerItem | None, dict]:
        w = self._latest
        if w is None:
            return None, {"avg_pct": None}
        avg = sum(w) / 4
        worst_i = max(range(4), key=lambda i: w[i])
        meas = {"avg_pct": avg, "worst_wheel": WHEELS[worst_i], "worst_pct": w[worst_i]}
        cfg, last = self.cfg, self._reported
        worst_txt = ""
        if w[worst_i] - avg >= 3.0:
            worst_txt = f" {WHEELS[worst_i].capitalize()} is the worst at {_num(w[worst_i], 0)}."

        if last is None:
            self._reported = avg
            meas["trend"] = "first"
            if avg < cfg.tyre_first_min_pct:    # optional: stay quiet about brand-new tyres
                return None, meas
            return (EngineerItem("tyres", 1, f"Tyre wear is averaging {_num(avg, 0)} percent.", meas),
                    meas)
        if avg <= last - cfg.tyre_fresh_drop_pct:
            self._reported = avg
            meas["trend"] = "fresh"
            return (EngineerItem("tyres", 2, f"Fresh tyres. Average wear is {_num(avg, 0)} percent.",
                                 meas), meas)
        rose = avg - last
        meas["rose_pct"] = rose
        crossed = [lv for lv in cfg.tyre_levels if last < lv <= avg]
        if crossed:
            self._reported = avg
            meas["trend"] = "level"
            return (EngineerItem("tyres", 3, f"Tyres are past {_num(crossed[-1], 0)} percent wear, "
                                 f"averaging {_num(avg, 0)}. Up {_num(rose, 0)} since the last call."
                                 + worst_txt, meas), meas)
        if rose >= cfg.tyre_step_pct:
            self._reported = avg
            meas["trend"] = "up"
            return (EngineerItem("tyres", 1, f"Tyre wear is up {_num(rose, 0)} to an average of "
                                 f"{_num(avg, 0)} percent." + worst_txt, meas), meas)
        meas["trend"] = "same"
        return None, meas


class SpeedMonitor:
    """Top speed at full throttle, compared at the same place on track over laps."""

    def __init__(self, cfg: EngineerConfig) -> None:
        self.cfg = cfg
        self._laps: dict[tuple[int, bool], dict[int, float]] = defaultdict(dict)  # key -> lap -> speed
        self._window: dict[tuple[int, bool, int], float] = {}
        self._peak = 0
        self._status = "ok"
        self._announced_drop = 0.0

    def add(self, lap: int, distance_m: float, speed_kph: float, throttle: float,
            brake: float, drs_open: bool) -> None:
        cfg = self.cfg
        if distance_m < 0 or throttle < cfg.speed_full_throttle or brake > 0.0 or speed_kph <= 0:
            return
        key = (int(distance_m // cfg.speed_slice_m), bool(drs_open))
        wkey = key + (lap,)
        if speed_kph > self._window.get(wkey, 0):
            self._window[wkey] = speed_kph
        laps = self._laps[key]
        if speed_kph > laps.get(lap, 0):
            laps[lap] = speed_kph
        self._peak = max(self._peak, int(speed_kph))
        # keep memory bounded
        if len(laps) > cfg.speed_baseline_laps + 3:
            for old in sorted(laps)[: len(laps) - (cfg.speed_baseline_laps + 3)]:
                del laps[old]

    def drop_window(self) -> None:
        self._window.clear()
        self._peak = 0

    def evaluate(self) -> tuple[EngineerItem | None, dict]:
        cfg = self.cfg
        window, self._window = self._window, {}
        peak, self._peak = self._peak, 0
        drops: list[float] = []
        for (sl, drs, lap), speed in window.items():
            earlier = sorted(l for l in self._laps[(sl, drs)] if l < lap)[-cfg.speed_baseline_laps:]
            if len(earlier) < cfg.speed_min_baseline_laps:
                continue
            baseline = statistics.median(self._laps[(sl, drs)][l] for l in earlier)
            drops.append(baseline - speed)
        meas: dict[str, Any] = {"peak_kph": peak or None, "slices": len(drops), "drop_kph": None}
        if len(drops) < cfg.speed_min_slices:
            return None, meas
        drop = statistics.mean(drops)
        meas["drop_kph"] = drop

        if self._status == "ok":
            if drop >= cfg.speed_drop_kph:
                self._status, self._announced_drop = "down", drop
                return (EngineerItem("speed", 3, f"Top speed at full throttle is down "
                        f"{_num(drop, 0)} kilometres per hour compared with your earlier laps.", meas), meas)
            return None, meas
        # currently "down"
        if drop <= cfg.speed_recover_kph:
            self._status = "ok"
            return (EngineerItem("speed", 1, "Top speed at full throttle is back to normal.", meas), meas)
        if drop >= self._announced_drop + cfg.speed_worse_step_kph:
            self._announced_drop = drop
            return (EngineerItem("speed", 3, f"Top speed is now down {_num(drop, 0)} kilometres per "
                    f"hour at full throttle. It is getting worse.", meas), meas)
        return None, meas


# --------------------------------------------------------------------------
# The engineer: feeds packets to the monitors and runs the 15-second check.
# --------------------------------------------------------------------------
class Engineer:
    def __init__(self, tracker, config: EngineerConfig | None = None) -> None:
        self.tracker = tracker
        self.cfg = config or EngineerConfig()
        self._subs: list[Callable[[EngineerReport], None]] = []
        self.subscriber_errors = 0
        self.reports = 0
        self.history: deque[dict] = deque(maxlen=80)   # one entry per check, for charts
        self.last_report: EngineerReport | None = None
        self._noted_gap_off = False
        self._reset(None)

    def _reset(self, uid: int | None) -> None:
        self._uid = uid
        self.gap = GapMonitor(self.cfg)
        self.tyres = TyreMonitor(self.cfg)
        self.speed = SpeedMonitor(self.cfg)
        self._next_check: float | None = None
        self._last_time = -1.0
        self._lap = 0
        self._dist = -1.0
        self._was_paused = False
        self._noted_gap_off = False

    def attach(self, dispatcher: PacketDispatcher) -> None:
        """Attach AFTER the tracker so the tracker's state is already up to date."""
        dispatcher.subscribe(self.handle, (PacketId.LAP_DATA, PacketId.CAR_TELEMETRY,
                                           PacketId.CAR_DAMAGE))

    def subscribe(self, callback: Callable[[EngineerReport], None]) -> None:
        self._subs.append(callback)

    # ---- helpers ----------------------------------------------------------
    def _name(self, idx: int) -> str:
        names = self.tracker.state.names
        if 0 <= idx < len(names) and names[idx]:
            return speakable_name(names[idx])
        return "the car"

    def _paused_reason(self) -> str | None:
        st = self.tracker.state
        if st.safety_car_status in (1, 2):
            return "safety car" if st.safety_car_status == 1 else "virtual safety car"
        if st.red_flag:
            return "red flag"
        if st.player.pit_status != 0:
            return "in the pits"
        return None

    def _gap_wanted(self) -> bool:
        return (not self.cfg.gap_races_only) or self.tracker.state.session_type in RACE_SESSION_TYPES

    # ---- packets ----------------------------------------------------------
    def handle(self, packet: Packet) -> None:
        h = packet.header
        if h.session_uid != self._uid or h.session_time < self._last_time - 5.0:
            self._reset(h.session_uid)           # new session, or the session restarted
        self._last_time = h.session_time
        me = h.player_car_index
        if me >= MAX_CARS:
            return
        if self._next_check is None:
            self._next_check = h.session_time + self.cfg.interval_s

        pid = packet.packet_id
        if pid == PacketId.LAP_DATA:
            self._on_lap_data(packet, me)
        elif pid == PacketId.CAR_TELEMETRY:
            self._on_telemetry(packet, me)
        elif pid == PacketId.CAR_DAMAGE:
            self.tyres.add(packet.body.cars[me].tyres_wear_pct)

        if h.session_time >= self._next_check:
            self._next_check = h.session_time + self.cfg.interval_s
            self._run_check(h.session_time)

    def _on_lap_data(self, packet: Packet, me: int) -> None:
        cars = packet.body.cars
        mine = cars[me]
        self._lap, self._dist = mine.lap_number, mine.lap_distance_m
        if self._paused_reason() or not self._gap_wanted() or mine.position <= 0:
            return
        if self.cfg.gap_skip_lap_one and mine.lap_number <= 1:
            return
        for idx, c in enumerate(cars):
            if (c.position == mine.position + 1 and c.result_status == RESULT_ACTIVE
                    and c.pit_status == 0):
                self.gap.add(idx, c.delta_to_car_in_front_ms / 1000.0)
                break

    def _on_telemetry(self, packet: Packet, me: int) -> None:
        if self._paused_reason() or self._dist < 0:
            return
        t = packet.body.cars[me]
        self.speed.add(self._lap, self._dist, t.speed_kph, t.throttle, t.brake, bool(t.drs))

    # ---- the 15-second check ---------------------------------------------
    def _run_check(self, now: float) -> None:
        reason = self._paused_reason()
        if reason:
            self.gap.evaluate(now, self._name)         # discard anything stale
            self.gap.reset_baseline()
            self.speed.drop_window()
            self._was_paused = True
            self._emit(EngineerReport(now, (), (), f"paused ({reason})", reason))
            return
        if self._was_paused:                            # first check after SC / pits: start fresh
            self._was_paused = False
            self.gap.evaluate(now, self._name)
            self.gap.reset_baseline()
            self.speed.drop_window()

        items: list[EngineerItem] = []
        parts: list[str] = []
        gap_s = tyre_avg = speed_drop = None

        if self._gap_wanted():
            item, m = self.gap.evaluate(now, self._name)
            gap_s = m.get("gap_s")
            if m.get("gap_s") is None:
                parts.append("gap behind --")
            else:
                trend = m.get("trend", "")
                parts.append(f"gap behind {m['gap_s']:.2f}s ({m['name']}, {trend})")
            if item:
                items.append(item)
        else:
            parts.append("gap behind off (not a race; use --gap-any-session)")

        item, m = self.tyres.evaluate()
        tyre_avg = m["avg_pct"]
        parts.append("tyre wear --" if m["avg_pct"] is None else
                     f"tyre wear {m['avg_pct']:.1f}% ({m.get('trend', '')})")
        if item:
            items.append(item)

        item, m = self.speed.evaluate()
        speed_drop = m["drop_kph"]
        if m["drop_kph"] is not None:
            parts.append(f"top speed {-m['drop_kph']:+.1f} km/h vs earlier laps ({m['slices']} slices)")
        elif m["peak_kph"]:
            parts.append(f"top speed {m['peak_kph']} km/h (building baseline, {m['slices']} slices)")
        else:
            parts.append("top speed -- (no full-throttle data)")
        if item:
            items.append(item)

        chosen = sorted(items, key=lambda i: -i.priority)[: self.cfg.max_lines]
        order = {"gap": 0, "tyres": 1, "speed": 2}
        chosen.sort(key=lambda i: order.get(i.topic, 9))      # speak in a steady order
        self.history.append({"t": round(now, 1), "lap": self._lap, "gap_s": gap_s,
                             "tyre_avg": tyre_avg, "speed_drop": speed_drop})
        self._emit(EngineerReport(now, tuple(i.text for i in chosen), tuple(chosen),
                                  " | ".join(parts)))

    def _emit(self, report: EngineerReport) -> None:
        self.reports += 1
        self.last_report = report
        for cb in self._subs:
            try:
                cb(report)
            except Exception:  # noqa: BLE001 - a bad subscriber must not stop the engineer
                self.subscriber_errors += 1
                if self.subscriber_errors <= 3:
                    log.exception("engineer subscriber %r failed", cb)
