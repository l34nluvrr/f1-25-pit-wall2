"""Fan decoded packets out to subscribers.

This is the seam later stages plug into (strategy, voice, logging...). A
handler that raises never takes down the receiver loop.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from typing import Callable, Iterable

from .protocol import Packet, PacketId

log = logging.getLogger("f1engineer.dispatcher")
Handler = Callable[[Packet], None]


class PacketDispatcher:
    def __init__(self) -> None:
        self._by_id: dict[PacketId, list[Handler]] = defaultdict(list)
        self._wildcard: list[Handler] = []
        self.handler_errors = 0

    def subscribe(self, handler: Handler, packet_ids: Iterable[PacketId] | None = None) -> None:
        """Subscribe to specific packet ids, or to everything if None."""
        if packet_ids is None:
            self._wildcard.append(handler)
        else:
            for pid in packet_ids:
                self._by_id[PacketId(pid)].append(handler)

    def dispatch(self, packet: Packet) -> None:
        for handler in (*self._by_id.get(packet.packet_id, ()), *self._wildcard):
            try:
                handler(packet)
            except Exception:  # noqa: BLE001 - isolate faulty subscribers
                self.handler_errors += 1
                if self.handler_errors <= 5:
                    log.exception("handler %r failed on %s", handler, packet.packet_id.name)
