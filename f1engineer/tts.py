"""Text-to-speech (Stage 6): the engineer talks.

* A small PowerShell worker (winvoice.ps1) speaks with the voices built into
  Windows, so nothing needs installing with pip. Needs speakers or headphones.
* `Speaker` decides WHAT gets said WHEN, so the engineer never talks over itself
  and never reads out old news:
      RADIO    (answers to your questions)  -> cuts in at once
      INCIDENT (penalties, crashes, DSQ, red flag, safety car) -> cuts in on routine talk
      ROUTINE  (the 15-second engineer)     -> waits its turn; dropped if it gets stale
* `prepare_for_speech()` rewrites text so a speech engine reads it well
  ("P3" -> "position 3", "DRS" -> "D R S", "VERSTAPPEN" -> "Verstappen").

Speaker test with no game:   python -m f1engineer.tts
"""
from __future__ import annotations

import argparse
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from .stt import SpeechError, powershell_command

log = logging.getLogger("f1engineer.tts")

VOICE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "winvoice.ps1")

ROUTINE, INCIDENT, RADIO = 1, 2, 3


# --------------------------------------------------------------------------
# Making text pleasant to listen to
# --------------------------------------------------------------------------
_SPELL_OUT = {"DRS": "D R S", "DNF": "D N F", "DSQ": "D S Q", "ERS": "E R S", "FIA": "F I A",
              "VSC": "V S C", "SC": "safety car", "MFD": "M F D"}
_KEEP_UPPER: set[str] = set()


def prepare_for_speech(text: str) -> str:
    t = " ".join(text.replace("’", "'").split())
    t = re.sub(r"\bkm/h\b", "kilometres per hour", t)
    t = re.sub(r"\b(\d+):(\d{2})\.(\d{3})\b",              # 1:24.500 -> 1 minute 24.5 seconds
               lambda m: f"{int(m.group(1))} minute{'s' if int(m.group(1)) != 1 else ''} "
                         f"{float(m.group(2) + '.' + m.group(3)):g} seconds", t)
    t = re.sub(r"\bP(\d{1,2})\b", r"position \1", t)
    t = re.sub(r"\(you\)", ", you,", t)
    t = re.sub(r"\s*\((.*?)\)", r", \1,", t)             # (car 5) -> , car 5,
    t = re.sub(r"\b[A-Z]{2,}\b",
               lambda m: _SPELL_OUT.get(m.group(0)) or
               (m.group(0) if m.group(0) in _KEEP_UPPER or len(m.group(0)) < 3 else m.group(0).title()), t)
    t = re.sub(r"\s*->\s*", " to ", t)
    t = re.sub(r"\s*[|]\s*", ", ", t)
    t = re.sub(r",\s*,", ",", t)
    t = re.sub(r"\s+([,.!?])", r"\1", t)
    return " ".join(t.split()).strip(" ,")


# --------------------------------------------------------------------------
# The worker process
# --------------------------------------------------------------------------
class VoiceWorker(Protocol):
    def speak(self, text: str) -> None: ...
    def cancel(self) -> None: ...
    def is_busy(self) -> bool: ...
    def wait_idle(self, timeout: float) -> bool: ...
    def close(self) -> None: ...


def voice_command(voice: str = "", rate: int = 0, volume: int = 100) -> list[str]:
    args = ["-Rate", str(rate), "-Volume", str(volume)]
    if voice:
        args += ["-Voice", voice]
    return powershell_command(VOICE_SCRIPT, *args)


class SpeechWorker:
    """Talks to the worker with SPEAK / CANCEL / QUIT lines. Command is a parameter for tests."""

    def __init__(self, command: list[str], ready_timeout_s: float = 60.0) -> None:
        self._command = command
        self._ready_timeout = ready_timeout_s
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._pending = 0                           # SPEAKs sent that have not finished yet
        self._idle = threading.Event()
        self._idle.set()
        self._events: queue.Queue[tuple[str, str]] = queue.Queue()
        self.voice_name = ""
        self.errors: list[str] = []
        self.voices: list[str] = []

    def open(self) -> str:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                bufsize=1, creationflags=flags)
        except OSError as exc:
            raise SpeechError(f"could not start the voice worker: {exc}") from exc
        threading.Thread(target=self._read_loop, name="tts-reader", daemon=True).start()
        deadline = time.monotonic() + self._ready_timeout
        noise: list[str] = []
        while True:
            try:
                kind, text = self._events.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise SpeechError("timed out waiting for the voice to load") from None
            if kind == "READY":
                self.voice_name = text
                return text
            if kind == "ERROR":
                raise SpeechError(text)
            if kind == "EXIT":
                detail = " | ".join(self.errors[-5:]) or "no details"
                raise SpeechError(f"the voice worker stopped unexpectedly ({detail})")
            noise.append(text)

    def _read_loop(self) -> None:
        assert self._proc and self._proc.stdout
        for raw in self._proc.stdout:
            line = raw.rstrip("\r\n")
            head, _, rest = line.partition(" ")
            if head in ("DONE", "CANCELLED"):
                with self._lock:
                    self._pending = max(0, self._pending - 1)
                    if self._pending == 0:
                        self._idle.set()
            elif head == "VOICE":
                self.voices.append(rest)
            elif head == "VOICES_END":
                self._events.put(("VOICES_END", ""))
            elif head in ("READY", "ERROR"):
                if head == "ERROR":
                    self.errors.append(rest)
                    with self._lock:                # a failed SPEAK must not block the queue forever
                        if self._pending:
                            self._pending -= 1
                            if self._pending == 0:
                                self._idle.set()
                self._events.put((head, rest))
            elif line.strip():
                self.errors.append(line.strip())
                del self.errors[:-8]
        self._events.put(("EXIT", ""))
        self._idle.set()

    def _send(self, line: str) -> None:
        if not self._proc or not self._proc.stdin or self._proc.poll() is not None:
            raise SpeechError("the voice worker is not running")
        try:
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()
        except OSError as exc:
            raise SpeechError(f"lost contact with the voice worker: {exc}") from exc

    def speak(self, text: str) -> None:
        text = " ".join(text.split())
        if not text:
            return
        with self._lock:
            self._pending += 1
            self._idle.clear()
        try:
            self._send("SPEAK " + text)
        except SpeechError:
            with self._lock:
                self._pending = max(0, self._pending - 1)
                if self._pending == 0:
                    self._idle.set()
            raise

    def cancel(self) -> None:
        if self.is_busy():
            self._send("CANCEL")

    def is_busy(self) -> bool:
        return not self._idle.is_set()

    def wait_idle(self, timeout: float) -> bool:
        return self._idle.wait(timeout)

    def list_voices(self, timeout: float = 10.0) -> list[str]:
        self.voices = []
        self._send("VOICES")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                kind, _ = self._events.get(timeout=0.2)
            except queue.Empty:
                continue
            if kind == "VOICES_END":
                break
        return list(self.voices)

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if not proc:
            return
        try:
            if proc.stdin and proc.poll() is None:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
        except OSError:
            pass
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if proc.stdout:
            proc.stdout.close()
        self._idle.set()


# --------------------------------------------------------------------------
# What to say, and when
# --------------------------------------------------------------------------
@dataclass(order=True)
class _Item:
    sort_key: tuple = field(init=False, repr=False)
    priority: int = field(compare=False)
    text: str = field(compare=False)
    created: float = field(compare=False)
    seq: int = field(compare=False)

    def __post_init__(self) -> None:
        self.sort_key = (-self.priority, self.seq)


class Speaker:
    """Priority queue in front of a VoiceWorker. Thread-safe."""

    def __init__(self, worker: VoiceWorker, *, max_age_s: dict[int, float] | None = None,
                 max_routine_queue: int = 4, clock: Callable[[], float] = time.monotonic,
                 on_spoken: Callable[[int, str], None] | None = None,
                 on_status: Callable[[str], None] | None = None,
                 speech_timeout_s: float = 30.0, prepare: bool = True) -> None:
        self._w = worker
        self._max_age = {ROUTINE: 20.0, INCIDENT: 60.0, RADIO: 1e9, **(max_age_s or {})}
        self._max_routine = max_routine_queue
        self._clock = clock
        self._on_spoken = on_spoken
        self._status = on_status or (lambda s: None)
        self._timeout = speech_timeout_s
        self._prepare = prepare
        self._cv = threading.Condition()
        self._items: list[_Item] = []
        self._seq = 0
        self._current: _Item | None = None
        self._stop = False
        self._thread: threading.Thread | None = None
        self.spoken: list[str] = []              # what was actually sent to the voice (for tests/logs)
        self.dropped = 0

    # ---- public ----------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="speaker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            self._items.clear()
            self._cv.notify_all()
        try:
            self._w.cancel()
        except SpeechError:
            pass

    def say(self, text: str, priority: int = ROUTINE) -> None:
        text = text.strip()
        if not text:
            return
        with self._cv:
            if any(i.text == text and i.priority == priority for i in self._items):
                return                                  # same thing already waiting
            self._seq += 1
            if priority >= INCIDENT:
                # important: waiting routine chatter is pointless now (incidents/answers still wait)
                self._drop([i for i in self._items if i.priority == ROUTINE])
            item = _Item(priority=priority, text=text, created=self._clock(), seq=self._seq)
            self._items.append(item)
            routine = [i for i in self._items if i.priority == ROUTINE]
            if len(routine) > self._max_routine:
                self._drop(sorted(routine, key=lambda i: i.seq)[: len(routine) - self._max_routine])
            if self._current is not None and self._current.priority == ROUTINE and priority > ROUTINE:
                try:
                    self._w.cancel()                    # cut off the less important thing
                except SpeechError as exc:
                    self._status(f"VOICE     {exc}")
            self._cv.notify_all()

    def pending(self) -> int:
        with self._cv:
            return len(self._items)

    def wait_until_quiet(self, timeout: float = 10.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._cv:
                if not self._items and self._current is None:
                    return True
            time.sleep(0.01)
        return False

    # ---- internals -------------------------------------------------------
    def _drop(self, items: list[_Item]) -> None:
        for i in items:
            if i in self._items:
                self._items.remove(i)
                self.dropped += 1

    def _next(self) -> _Item | None:
        now = self._clock()
        stale = [i for i in self._items if now - i.created > self._max_age.get(i.priority, 60.0)]
        self._drop(stale)
        if not self._items:
            return None
        best = min(self._items)
        self._items.remove(best)
        return best

    def _loop(self) -> None:
        while True:
            with self._cv:
                while not self._stop and not self._items:
                    self._cv.wait(timeout=0.5)
                if self._stop:
                    return
                item = self._next()
                if item is None:
                    continue
                self._current = item
            try:
                if not self._w.wait_idle(self._timeout):    # e.g. a cancel still finishing
                    self._status("VOICE     the voice did not finish in time; continuing")
                spoken = prepare_for_speech(item.text) if self._prepare else item.text
                self.spoken.append(spoken)
                self._w.speak(spoken)
                with self._cv:
                    outranked = any(i.priority > item.priority for i in self._items)
                if outranked:                           # something more important arrived meanwhile
                    self._w.cancel()
                if not self._w.wait_idle(self._timeout):
                    self._status("VOICE     the voice did not finish in time; continuing")
                    try:
                        self._w.cancel()
                    except SpeechError:
                        pass
                if self._on_spoken:
                    self._on_spoken(item.priority, spoken)
            except SpeechError as exc:
                self._status(f"VOICE     could not speak: {exc}")
                time.sleep(0.5)
            finally:
                with self._cv:
                    self._current = None
                    self._cv.notify_all()


# --------------------------------------------------------------------------
# Stand-alone speaker test:  python -m f1engineer.tts
# --------------------------------------------------------------------------
SAMPLE_LINES = [
    "Radio check. Can you hear me?",
    "Gap to Norris behind is 0.899 seconds, they have DRS.",
    "Tyre wear is up 4 to an average of 38 percent. Front left is the worst at 41.",
    "Top speed at full throttle is down 7 kilometres per hour compared with your earlier laps.",
    "Hamilton has been given a 5 second penalty for corner cutting.",
]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m f1engineer.tts",
                                description="Test the engineer's voice (no game needed).")
    p.add_argument("--say", default=None, help="say this sentence instead of the samples")
    p.add_argument("--list-voices", action="store_true", help="list installed voices and exit")
    p.add_argument("--speak-voice", default="", help="use this voice (see --list-voices)")
    p.add_argument("--speak-rate", type=int, default=0, help="-10 (slow) to 10 (fast)")
    p.add_argument("--speak-volume", type=int, default=100, help="0 to 100")
    args = p.parse_args(argv)
    try:
        worker = SpeechWorker(voice_command(args.speak_voice, args.speak_rate, args.speak_volume))
        print("Loading the Windows voice...", flush=True)
        name = worker.open()
    except SpeechError as exc:
        print(f"ERROR: {exc}")
        return 2
    try:
        if args.list_voices:
            for v in worker.list_voices():
                print(" ", v)
            return 0
        print(f"Voice: {name}. You should hear the lines below.\n", flush=True)
        lines = [args.say] if args.say else SAMPLE_LINES
        for line in lines:
            spoken = prepare_for_speech(line)
            print(f"  text:   {line}\n  spoken: {spoken}", flush=True)
            worker.speak(spoken)
            worker.wait_idle(30)
        print("\nDone. If you heard nothing, check your PC volume and the default output device.")
    except SpeechError as exc:
        print(f"ERROR: {exc}")
        return 2
    finally:
        worker.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
