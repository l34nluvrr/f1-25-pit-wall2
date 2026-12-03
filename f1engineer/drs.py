"""Learn DRS zones and detection points from live telemetry.

WHY LEARN THEM: the F1 25 UDP format (2025) does NOT publish DRS zone or
detection-point locations. It only says, for each car and frame:
  * m_drsAllowed            - 1 while DRS may be opened
  * m_drsActivationDistance - 0, or "DRS will be available in X metres"
and the car's lap distance comes from Lap Data. So we watch where
m_drsAllowed switches on/off along the lap, and where the activation distance
first becomes non-zero (a detection point: lap distance there + X = zone start).

ANY CAR CAN TEACH IT: every running car is watched separately (the game reports
DRS for all of them), so zones are learned from the whole field, not only from you.
A zone is usually confirmed within a lap or two of a race even if you never get DRS.

Nothing here is trusted from one lap. Observations are clustered and a zone is
only "confirmed" once it has been seen several times. Results are saved per
track so they carry over to later sessions.

LIMITS (not yet verified against real PS5 data, so check them in a session):
  * How the game reports m_drsAllowed / activation distance in practice vs
    race sessions may differ; the learner records what it sees.
  * A zone that straddles the start/finish line is stored with end < start.
"""
from __future__ import annotations

import json
import logging
import os
import statistics
import tempfile
from dataclasses import dataclass

log = logging.getLogger("f1engineer.drs")

CLUSTER_TOLERANCE_M = 50.0     # same zone if starts are within this many metres
DETECTION_MATCH_M = 80.0       # detection belongs to a zone if its predicted start is this close
MIN_ZONE_LENGTH_M = 30.0       # shorter flickers are ignored
MAX_ZONE_FRACTION = 0.40       # a "zone" longer than this share of the lap is not DRS
CONFIRM_OBSERVATIONS = 3
MAX_STORED = 200


@dataclass
class _CarSpan:
    """What we are tracking for ONE car between packets."""
    open_start: float | None = None
    wrapped: bool = False
    prev_allowed: bool | None = None
    prev_act: int = 0
    prev_dist: float | None = None


@dataclass(frozen=True, slots=True)
class DrsZone:
    start_m: float
    end_m: float                      # < start_m means the zone crosses the line
    detection_m: float | None         # learned detection point, if seen
    observations: int
    confirmed: bool

    def length_m(self, track_length_m: float) -> float:
        return (self.end_m - self.start_m) % track_length_m


def _circ(a: float, b: float, length: float) -> float:
    d = abs(a - b) % length
    return min(d, length - d)


def _median_circular(values: list[float], length: float) -> float:
    """Median that behaves for values on both sides of the start/finish line."""
    ref = values[0]
    unwrapped = []
    for v in values:
        d = (v - ref + length / 2) % length - length / 2
        unwrapped.append(ref + d)
    return statistics.median(unwrapped) % length


class TrackStore:
    """One small JSON file per track, written atomically."""

    def __init__(self, directory: str, prefix: str = "track") -> None:
        self.directory = directory
        self.prefix = prefix

    def _path(self, track_id: int) -> str:
        return os.path.join(self.directory, f"{self.prefix}_{track_id}.json")

    def load(self, track_id: int) -> dict | None:
        try:
            with open(self._path(track_id), encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("could not read saved track data for track %d: %s", track_id, exc)
            return None

    def save(self, track_id: int, payload: dict) -> bool:
        try:
            os.makedirs(self.directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.directory, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=1)
            os.replace(tmp, self._path(track_id))
            return True
        except OSError as exc:
            log.warning("could not save track data for track %d: %s", track_id, exc)
            return False


class DrsLearner:
    def __init__(self, store: TrackStore | None = None) -> None:
        self.store = store
        self.track_id: int | None = None
        self.track_name = ""
        self.length_m = 0.0
        self.dirty = False
        self._zone_obs: list[tuple[float, float]] = []       # (start, end)
        self._det_obs: list[tuple[float, float]] = []        # (detection point, predicted zone start)
        self._cars: dict[int, _CarSpan] = {}
        self._reset_tracking()

    # ---- track selection -------------------------------------------------
    def set_track(self, track_id: int, name: str, length_m: float) -> int:
        """Switch track; returns how many saved observations were loaded."""
        self.save()
        self.track_id, self.track_name, self.length_m = track_id, name, float(length_m)
        self._zone_obs, self._det_obs, self.dirty = [], [], False
        self._reset_tracking()
        if not self.store or not length_m:
            return 0
        data = self.store.load(track_id)
        if not data:
            return 0
        if abs(float(data.get("length_m", 0)) - length_m) > 5:
            log.warning("saved data for track %d has a different length; ignoring it", track_id)
            return 0
        try:
            self._zone_obs = [(float(a), float(b)) for a, b in data.get("zone_observations", [])]
            self._det_obs = [(float(a), float(b)) for a, b in data.get("detection_observations", [])]
        except (TypeError, ValueError):
            self._zone_obs, self._det_obs = [], []
        return len(self._zone_obs)

    def save(self) -> None:
        if not (self.dirty and self.store and self.track_id is not None):
            return
        payload = {
            "track_id": self.track_id, "name": self.track_name, "length_m": self.length_m,
            "zone_observations": self._zone_obs[-MAX_STORED:],
            "detection_observations": self._det_obs[-MAX_STORED:],
        }
        if self.store.save(self.track_id, payload):
            self.dirty = False

    # ---- live observation ------------------------------------------------
    def _reset_tracking(self) -> None:
        self._cars = {}

    def reset_tracking(self, car: int | None = None) -> None:
        """Forget the in-progress span (flashback, pit entry, safety car...).
        With `car`, forget only that car; otherwise every car."""
        if car is None:
            self._reset_tracking()
        else:
            self._cars.pop(car, None)

    def observe(self, distance_m: float, allowed: bool, activation_distance_m: int,
                eligible: bool = True, car: int = 0) -> None:
        """One reading for one car: its lap distance and what the game says about its DRS."""
        L = self.length_m
        if not L:
            return
        if not eligible or distance_m > L * 1.05:
            self._cars.pop(car, None)
            return
        if distance_m < 0:  # before the line at the start of a session
            return
        tr = self._cars.get(car)
        if tr is None:
            tr = self._cars[car] = _CarSpan()

        if tr.prev_dist is not None and distance_m < tr.prev_dist - 0.5 * L:
            if tr.open_start is not None:
                tr.wrapped = True      # span carries across the start/finish line
        was, prev_act = tr.prev_allowed, tr.prev_act
        tr.prev_dist, tr.prev_allowed, tr.prev_act = distance_m, allowed, activation_distance_m

        if allowed and was is False:
            tr.open_start, tr.wrapped = distance_m, False
        elif not allowed and was is True and tr.open_start is not None:
            self._close_span(tr, tr.open_start, distance_m)
            tr.open_start = None

        if activation_distance_m > 0 and prev_act == 0 and not allowed:
            predicted_start = (distance_m + activation_distance_m) % L
            self._det_obs.append((distance_m, predicted_start))
            self._det_obs = self._det_obs[-MAX_STORED:]
            self.dirty = True

    def _close_span(self, tr: _CarSpan, start: float, end: float) -> None:
        L = self.length_m
        span = (end - start) % L if (tr.wrapped or end < start) else end - start
        tr.wrapped = False
        if span < MIN_ZONE_LENGTH_M or span > MAX_ZONE_FRACTION * L:
            return
        self._zone_obs.append((start, end))
        self._zone_obs = self._zone_obs[-MAX_STORED:]
        self.dirty = True

    # ---- results ---------------------------------------------------------
    def zones(self, min_observations: int = 1) -> list[DrsZone]:
        L = self.length_m
        if not L or not self._zone_obs:
            return []
        groups: list[list[tuple[float, float]]] = []
        for s, e in sorted(self._zone_obs):
            for g in groups:
                if _circ(s, g[0][0], L) <= CLUSTER_TOLERANCE_M:
                    g.append((s, e))
                    break
            else:
                groups.append([(s, e)])
        out: list[DrsZone] = []
        for g in groups:
            if len(g) < min_observations:
                continue
            start = _median_circular([s for s, _ in g], L)
            end = _median_circular([e for _, e in g], L)
            dets = [d for d, predicted in self._det_obs
                    if _circ(predicted, start, L) <= DETECTION_MATCH_M]
            out.append(DrsZone(round(start, 1), round(end, 1),
                               round(_median_circular(dets, L), 1) if dets else None,
                               len(g), len(g) >= CONFIRM_OBSERVATIONS))
        return sorted(out, key=lambda z: z.start_m)

    def next_zone(self, distance_m: float, min_observations: int = 2
                  ) -> tuple[DrsZone, float, bool] | None:
        """(zone, metres until its start, currently_inside) for the nearest zone ahead."""
        L = self.length_m
        zones = self.zones(min_observations)
        if not L or not zones:
            return None
        for z in zones:
            if (distance_m - z.start_m) % L < z.length_m(L):
                return z, 0.0, True
        best = min(zones, key=lambda z: (z.start_m - distance_m) % L)
        return best, (best.start_m - distance_m) % L, False
