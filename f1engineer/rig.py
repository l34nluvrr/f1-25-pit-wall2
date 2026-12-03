"""One person's complete engineer: dispatcher, tracker, engineer, radio and feed (no terminal, no files).

The hosted site keeps one Rig per signed-in driver. Packets go in through `feed_datagram`;
the web page reads `state()` and `map()` and asks questions with `ask()`.
"""
from __future__ import annotations

import logging
import threading
import time

from .dashboard import Feed, build_map, build_standings, build_state
from .dispatcher import PacketDispatcher
from .engineer import Engineer, EngineerConfig
from .protocol import ProtocolError, decode_packet
from .radio import Radio
from .strategy import PitAdvisor
from .tracker import RaceStateTracker

log = logging.getLogger("f1engineer.rig")

SPOKEN_INCIDENTS = {"penalty", "penalty_other", "retirement", "disqualification",
                    "collision", "red_flag", "safety_car_event", "chequered_flag"}
INCIDENT_KINDS = {"penalty", "penalty_other", "retirement", "disqualification", "collision"}
FLAG_KINDS = {"red_flag", "safety_car_event", "chequered_flag", "yellow_zones"}
FASTEST = ("fastest_lap", "fastest_lap_near", "fastest_lap_other")


class Rig:
    def __init__(self, data_dir: str | None = None) -> None:
        self.dispatcher = PacketDispatcher()
        self.tracker = RaceStateTracker(data_dir, snapshot_interval_s=0)
        self.tracker.attach(self.dispatcher)
        self.engineer = Engineer(self.tracker, EngineerConfig())
        self.engineer.attach(self.dispatcher)          # after the tracker so its state is current
        self.advisor = PitAdvisor(self.tracker, self.engineer)
        self.advisor.attach(self.dispatcher)
        self.radio = Radio(self.tracker, self.advisor)
        self.radio.attach(self.dispatcher)
        self.feed = Feed()
        self.lock = threading.Lock()                   # one batch of packets at a time
        self.last_seen = time.monotonic()
        self.packets = 0
        self.rejected = 0
        lap = lambda: self.tracker.state.player.lap_number  # noqa: E731
        self.engineer.subscribe(lambda r: [self.feed.add("engineer", t, lap(), speak=True)
                                           for t in r.lines])

        def on_change(c) -> None:
            if c.kind in INCIDENT_KINDS | FLAG_KINDS:
                self.feed.add("incident" if c.kind in INCIDENT_KINDS else "flag", c.detail, lap(),
                              speak=c.kind in SPOKEN_INCIDENTS)
            elif c.kind in FASTEST:
                self.feed.add("best", c.detail, lap(), speak=c.kind != "fastest_lap_other")

        self.tracker.subscribe(on_change)
        self.advisor.subscribe(lambda c: self.feed.add("box", c.text, c.lap, speak=True))

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    def feed_datagrams(self, datagrams) -> tuple[int, int]:
        """Decode and dispatch raw UDP payloads. Returns (accepted, rejected)."""
        ok = bad = 0
        with self.lock:
            for data in datagrams:
                try:
                    packet = decode_packet(data)
                except (ProtocolError, ValueError, KeyError, IndexError, TypeError):
                    bad += 1
                    continue
                except Exception:  # noqa: BLE001 - a hostile packet must never kill the server
                    log.exception("decode failed")
                    bad += 1
                    continue
                self.dispatcher.dispatch(packet)
                ok += 1
        self.packets += ok
        self.rejected += bad
        self.touch()
        return ok, bad

    def state(self, since: int = 0) -> dict:
        return build_state(self.tracker, self.radio, self.engineer, self.feed, since, self.advisor)

    def standings(self) -> dict:
        return build_standings(self.tracker, self.radio)

    def map(self) -> dict:
        return build_map(self.tracker)

    def ask(self, question: str) -> str:
        answer = self.radio.ask(question)
        lap = self.tracker.state.player.lap_number
        self.feed.add("you", question, lap)
        self.feed.add("radio", answer, lap, speak=True)
        return answer

    def close(self) -> None:
        self.tracker.close()
