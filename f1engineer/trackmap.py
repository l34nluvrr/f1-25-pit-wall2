"""Learn the shape of each track from the cars' world positions.

HOW IT WORKS
  * The Motion packet gives every car's world position (x, z, in metres).
  * The Lap Data packet gives every car's distance along the lap.
  * The lap is cut into BIN_M-metre slices. Each time a car enters a new slice we
    keep ONE (x, z) sample for it. The outline is the median of the recent samples
    in each slice, so a car running wide, spinning or crawling back to the pits
    does not bend the map.
  * All the cars teach the map at the same time, so it is usually complete well
    inside the first lap. It is saved per track (map_<id>.json) and loaded at the
    start of the next session, so a track you have driven before shows at once.

NOT LEARNED FROM: cars in the pits or the garage, cars that are not running, cars
that are almost stopped, and samples at (0, 0) (the game sends zeros for empty slots).

The map can be mirrored or rotated compared with the game's own map; that depends on
the game's coordinate system, so the dashboard has a mirror button.
"""
from __future__ import annotations

import logging
import math
import statistics
import threading
from collections import deque

from .drs import TrackStore

log = logging.getLogger("f1engineer.trackmap")

BIN_M = 20.0               # one outline point per this many metres of lap
SAMPLES_PER_BIN = 15       # recent samples kept per slice (median of these)
SEED_COPIES = 3            # a saved point counts as this many samples when loaded
COMPLETE_AT = 0.97         # share of slices filled that counts as "the whole track"
MIN_SPEED_MS = 8.0         # slower than this is not racing (stopped car, crawling)
REFRESH_EVERY = 600        # once complete, tell the page about refinements this often
MAX_FILL_BINS = 3          # small holes in the outline are bridged by a straight line


class TrackMapLearner:
    def __init__(self, store: TrackStore | None = None) -> None:
        self.store = store
        self.track_id: int | None = None
        self.name = ""
        self.length_m = 0.0
        self.rev = 0                     # changes whenever the outline changes enough to redraw
        self.dirty = False
        self._lock = threading.Lock()
        self._bins: list[deque] = []
        self._last_bin: dict[int, int] = {}
        self._since_rev = 0

    # ---- track selection -------------------------------------------------
    @property
    def n_bins(self) -> int:
        return len(self._bins)

    def set_track(self, track_id: int, name: str, length_m: float) -> int:
        """Switch track; returns how many slices were loaded from disk."""
        if (track_id, float(length_m)) == (self.track_id, self.length_m) and self._bins:
            return 0                                     # same track: keep what we have
        self.save()
        n = math.ceil(length_m / BIN_M) if length_m and length_m > 0 else 0
        with self._lock:
            self.track_id, self.name, self.length_m = track_id, name, float(length_m)
            self._bins = [deque(maxlen=SAMPLES_PER_BIN) for _ in range(n)]
            self._last_bin = {}
            self._since_rev = 0
            self.dirty = False
            self.rev += 1
        if not (self.store and n):
            return 0
        data = self.store.load(track_id)
        if not data:
            return 0
        if abs(float(data.get("length_m", 0)) - length_m) > 5 or data.get("bin_m") != BIN_M:
            log.warning("saved map for track %d does not match this track; ignoring it", track_id)
            return 0
        points = data.get("points")
        if not isinstance(points, list) or len(points) != n:
            return 0
        loaded = 0
        with self._lock:
            for dq, p in zip(self._bins, points):
                try:
                    if p is not None:
                        dq.extend([(float(p[0]), float(p[1]))] * SEED_COPIES)
                        loaded += 1
                except (TypeError, ValueError, IndexError):
                    continue
            self.rev += 1
        return loaded

    # ---- learning --------------------------------------------------------
    def observe(self, car: int, distance_m: float, x: float, z: float) -> bool:
        """Offer one car's position. Returns True if it was kept."""
        n = len(self._bins)
        if not n or distance_m < 0 or distance_m >= self.length_m:
            return False
        if x == 0.0 and z == 0.0:
            return False
        b = min(int(distance_m // BIN_M), n - 1)
        if self._last_bin.get(car) == b:                  # still in the same slice
            return False
        self._last_bin[car] = b
        with self._lock:
            dq = self._bins[b]
            first = not dq
            dq.append((x, z))
            self.dirty = True
            self._since_rev += 1
            if first or (self._since_rev >= REFRESH_EVERY and self._coverage_locked() >= COMPLETE_AT):
                self.rev += 1
                self._since_rev = 0
        return True

    def forget_cars(self) -> None:
        """Forget which slice each car was last in (after a flashback or restart)."""
        self._last_bin = {}

    # ---- reading ---------------------------------------------------------
    def _coverage_locked(self) -> float:
        n = len(self._bins)
        return sum(1 for dq in self._bins if dq) / n if n else 0.0

    def coverage(self) -> float:
        with self._lock:
            return self._coverage_locked()

    @property
    def complete(self) -> bool:
        return self.coverage() >= COMPLETE_AT

    def _raw_points(self) -> list[tuple[float, float] | None]:
        with self._lock:
            out: list[tuple[float, float] | None] = []
            for dq in self._bins:
                if not dq:
                    out.append(None)
                else:
                    out.append((round(statistics.median(p[0] for p in dq), 1),
                                round(statistics.median(p[1] for p in dq), 1)))
        return out

    def outline(self, fill_gaps: bool = True) -> list[tuple[float, float] | None]:
        """One point per slice, in lap order. Small holes are bridged; long ones stay None."""
        pts = self._raw_points()
        n = len(pts)
        if not fill_gaps or n < 3 or all(p is None for p in pts):
            return pts
        known = [i for i, p in enumerate(pts) if p is not None]
        out = list(pts)
        for a, b in zip(known, known[1:] + [known[0] + n]):   # consecutive known slices, wrapping round
            hole = b - a - 1
            if 0 < hole <= MAX_FILL_BINS:
                pa, pb = pts[a % n], pts[b % n]
                for k in range(1, hole + 1):
                    t = k / (hole + 1)
                    out[(a + k) % n] = (round(pa[0] + (pb[0] - pa[0]) * t, 1),
                                        round(pa[1] + (pb[1] - pa[1]) * t, 1))
        return out

    # ---- saving ----------------------------------------------------------
    def save(self) -> None:
        if not (self.dirty and self.store and self.track_id is not None and self._bins):
            return
        payload = {"track_id": self.track_id, "name": self.name, "length_m": self.length_m,
                   "bin_m": BIN_M, "points": [list(p) if p else None for p in self._raw_points()]}
        if self.store.save(self.track_id, payload):
            self.dirty = False
