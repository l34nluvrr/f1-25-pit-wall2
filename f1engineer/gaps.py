"""Heuristic detection of lost UDP packets.

UDP has no sequence numbers, so loss can only be *estimated*. EA documents that
the "rate as specified in menus" packets (motion, lap data, car telemetry, car
status) are sent together on the same frame, so for each of those types we
watch the overall frame identifier. We learn the usual step between packets
(e.g. 3 frames for 20 Hz at 60 fps) and flag steps that are a whole multiple
of it. Treat the result as an estimate, not an exact count.
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field

from .protocol import PacketHeader, PacketId

TRACKED = frozenset({PacketId.MOTION, PacketId.LAP_DATA,
                     PacketId.CAR_TELEMETRY, PacketId.CAR_STATUS})


@dataclass
class _Track:
    session_uid: int
    last_frame: int
    deltas: deque = field(default_factory=lambda: deque(maxlen=100))


class GapDetector:
    def __init__(self, min_samples: int = 20, max_gap_frames: int = 300) -> None:
        self._min_samples = min_samples
        self._max_gap = max_gap_frames
        self._tracks: dict[int, _Track] = {}
        self.out_of_order = 0     # duplicate / reordered packets
        self.discontinuities = 0  # big jumps (pause, menu, session change) - not counted as loss

    def observe(self, header: PacketHeader) -> int:
        """Return the estimated number of packets lost just before this one."""
        if header.packet_id not in TRACKED:
            return 0
        frame = header.overall_frame_identifier
        track = self._tracks.get(header.packet_id)
        if track is None or track.session_uid != header.session_uid:
            self._tracks[header.packet_id] = _Track(header.session_uid, frame)
            return 0
        delta = frame - track.last_frame
        if delta <= 0:
            self.out_of_order += 1
            return 0
        track.last_frame = frame
        if len(track.deltas) < self._min_samples:
            track.deltas.append(delta)
            return 0
        stride = Counter(track.deltas).most_common(1)[0][0]
        steps = round(delta / stride)
        if steps <= 1:
            track.deltas.append(delta)
            return 0
        if delta > self._max_gap:
            self.discontinuities += 1
            return 0
        return steps - 1
