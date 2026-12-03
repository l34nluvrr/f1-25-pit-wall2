"""Speech-to-text (Stage 5): hold a key, ask a question out loud, release.

How it works
------------
* A global push-to-talk key is polled with the Windows API (works while the game
  or another window has focus). No pip packages are needed.
* While the key is held, a small PowerShell worker (winspeech.ps1) listens to
  the default microphone with the speech recognition built into Windows.
* When the key is released the worker returns the text, which is cleaned up
  (driver names that were misheard are corrected) and handed to a callback,
  normally Radio.ask(). Text-to-speech comes in a later stage.

Test it on its own with:   python -m f1engineer.stt
"""
from __future__ import annotations

import argparse
import difflib
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Iterable

log = logging.getLogger("f1engineer.stt")

WORKER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "winspeech.ps1")


class SpeechError(Exception):
    """Voice input cannot start or the recognizer reported a problem."""


# --------------------------------------------------------------------------
# Push-to-talk key
# --------------------------------------------------------------------------
_NAMED_KEYS = {
    "space": 0x20, "tab": 0x09, "enter": 0x0D, "shift": 0x10, "ctrl": 0x11, "alt": 0x12,
    "lshift": 0xA0, "rshift": 0xA1, "lctrl": 0xA2, "rctrl": 0xA3, "lalt": 0xA4, "ralt": 0xA5,
    "pause": 0x13, "capslock": 0x14, "pageup": 0x21, "pagedown": 0x22, "end": 0x23,
    "home": 0x24, "insert": 0x2D, "delete": 0x2E, "scrolllock": 0x91, "`": 0xC0,
}


def parse_key(name: str) -> int:
    """'f9' -> virtual-key code 0x78. Raises SpeechError for names it does not know."""
    n = name.strip().lower()
    if m := re.fullmatch(r"f(\d{1,2})", n):
        if 1 <= int(m.group(1)) <= 24:
            return 0x70 + int(m.group(1)) - 1
    if m := re.fullmatch(r"(?:num|numpad)(\d)", n):
        return 0x60 + int(m.group(1))
    if len(n) == 1 and (n.isalpha() or n.isdigit()):
        return ord(n.upper())
    if n in _NAMED_KEYS:
        return _NAMED_KEYS[n]
    raise SpeechError(f"unknown push-to-talk key '{name}'. Try f8, f9, f10, space, ctrl, "
                      f"rctrl, capslock, scrolllock, pause, insert, home, numpad0 ...")


def windows_key_reader(vk: int) -> Callable[[], bool]:
    """Function returning True while the key is physically held (any window focused)."""
    if os.name != "nt":
        raise SpeechError("the push-to-talk key is read with the Windows API, so voice input "
                          "only works on Windows")
    import ctypes
    get_state = ctypes.windll.user32.GetAsyncKeyState
    return lambda: bool(get_state(vk) & 0x8000)


def beep_cue(kind: str) -> None:
    """Short audible cue so you know when the mic opens/closes (Windows only)."""
    try:
        import winsound
        winsound.Beep({"start": 880, "stop": 660, "error": 300}.get(kind, 600), 70)
    except Exception:  # noqa: BLE001 - a missing beep must never matter
        pass


# --------------------------------------------------------------------------
# The worker process (PowerShell on Windows)
# --------------------------------------------------------------------------
def powershell_command(script: str, *script_args: str) -> list[str]:
    """Command line that runs a .ps1 worker with Windows PowerShell."""
    if os.name != "nt":
        raise SpeechError("voice input and output use the speech built into Windows, so they "
                          "only work on Windows")
    ps = shutil.which("powershell") or shutil.which("powershell.exe")
    if not ps:
        raise SpeechError("could not find powershell.exe on this PC")
    return [ps, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", script, *script_args]


def windows_command(culture: str = "en-US") -> list[str]:
    return powershell_command(WORKER_SCRIPT, "-Culture", culture)


class WorkerRecognizer:
    """Talks to a worker process using the START / STOP / QUIT line protocol.

    The command is a parameter so tests can use a fake worker.
    """

    def __init__(self, command: list[str], ready_timeout_s: float = 60.0,
                 result_timeout_s: float = 10.0) -> None:
        self._command = command
        self._ready_timeout = ready_timeout_s
        self._result_timeout = result_timeout_s
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue[tuple[str, str]] = queue.Queue()
        self._noise: list[str] = []
        self.culture = ""

    # ---- process management ----------------------------------------------
    def open(self) -> str:
        """Start the worker and wait until the recognizer is loaded. Returns its culture."""
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                bufsize=1, creationflags=flags)
        except OSError as exc:
            raise SpeechError(f"could not start the speech worker: {exc}") from exc
        threading.Thread(target=self._read_loop, name="stt-reader", daemon=True).start()
        kind, text = self._wait(("READY",), self._ready_timeout, what="the speech engine to load")
        self.culture = text
        return text

    def _read_loop(self) -> None:
        assert self._proc and self._proc.stdout
        for raw in self._proc.stdout:
            line = raw.rstrip("\r\n")
            head, _, rest = line.partition(" ")
            if head in ("READY", "RESULT", "ERROR"):
                self._lines.put((head, rest))
            elif line.strip():
                self._noise.append(line.strip())     # e.g. PowerShell error text
                del self._noise[:-8]
        self._lines.put(("EXIT", ""))

    def _wait(self, kinds: Iterable[str], timeout: float, what: str) -> tuple[str, str]:
        deadline = time.monotonic() + timeout
        while True:
            try:
                kind, text = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise SpeechError(f"timed out waiting for {what}") from None
            if kind in kinds:
                return kind, text
            if kind == "ERROR":
                raise SpeechError(text or "the speech engine reported an error")
            if kind == "EXIT":
                detail = " | ".join(self._noise) or "no details"
                raise SpeechError(f"the speech worker stopped unexpectedly ({detail})")
            # stale line from an earlier exchange: ignore

    def _send(self, line: str) -> None:
        if not self._proc or not self._proc.stdin or self._proc.poll() is not None:
            raise SpeechError("the speech worker is not running")
        try:
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()
        except OSError as exc:
            raise SpeechError(f"lost contact with the speech worker: {exc}") from exc

    # ---- the recognizer interface ------------------------------------------
    def begin(self) -> None:
        self._drain()
        self._send("START")

    def finish(self) -> str:
        self._send("STOP")
        _, text = self._wait(("RESULT",), self._result_timeout, what="the recognized text")
        return text

    def _drain(self) -> None:
        while True:
            try:
                self._lines.get_nowait()
            except queue.Empty:
                return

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
                proc.stdin.close()                # end of input also tells the worker to exit
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if proc.stdout:
            proc.stdout.close()


# --------------------------------------------------------------------------
# Cleaning up what the recogniser heard
# --------------------------------------------------------------------------
# Words the radio understands: never "correct" these into driver names.
KEYWORDS = {
    "gap", "behind", "ahead", "front", "back", "leader", "first", "position", "where", "tyres",
    "tires", "tyre", "tire", "wear", "fuel", "lap", "laps", "last", "best", "fastest", "penalties",
    "penalty", "warning", "warnings", "flag", "flags", "safety", "weather", "drs", "speed", "fast",
    "help", "who", "what", "which", "how", "much", "many", "left", "have", "does", "with",
    "driver", "car", "chasing", "close", "time", "the", "and", "any", "there", "this", "that",
}
# Small, safe fixes for things speech engines commonly get wrong with these words.
MISHEARD = {"gab": "gap", "gaps": "gap", "gat": "gap", "tiers": "tyres", "fewel": "fuel",
            "d r s": "drs", "dee are ess": "drs"}


def clean_transcript(text: str, driver_names: Iterable[str] = ()) -> str:
    """Tidy a transcript and correct near-miss driver names ('versa pen' stays, 'verstapen' -> name)."""
    text = " ".join(text.replace("’", "'").split())
    if not text:
        return ""
    for wrong, right in MISHEARD.items():
        text = re.sub(rf"\b{re.escape(wrong)}\b", right, text, flags=re.IGNORECASE)
    names = {n.lower(): n for n in driver_names if n and len(n) >= 3}
    if not names:
        return text
    out = []
    for word in text.split():
        bare = re.sub(r"[^\w']", "", word).lower()
        if len(bare) >= 4 and bare not in KEYWORDS and bare not in names:
            close = [n for n in difflib.get_close_matches(bare, names, n=3, cutoff=0.78)
                     if n[0] == bare[0]]
            if close:
                word = names[close[0]]
        out.append(word)
    return " ".join(out)


# --------------------------------------------------------------------------
# Push-to-talk controller
# --------------------------------------------------------------------------
class VoiceInput:
    """Polls the key; while it is held the recognizer listens; on release the text is delivered."""

    def __init__(self, recognizer, key_is_down: Callable[[], bool],
                 on_text: Callable[[str], None], *,
                 driver_names: Callable[[], Iterable[str]] = lambda: (),
                 on_status: Callable[[str], None] | None = None,
                 cue: Callable[[str], None] | None = None,
                 poll_s: float = 0.02, min_hold_s: float = 0.3, max_hold_s: float = 20.0,
                 release_tail_s: float = 0.35, max_errors: int = 5,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._rec, self._down, self._on_text = recognizer, key_is_down, on_text
        self._names = driver_names
        self._status = on_status or (lambda s: print(s, flush=True))
        self._cue = cue or (lambda kind: None)
        self._poll, self._min_hold, self._max_hold = poll_s, min_hold_s, max_hold_s
        self._tail, self._max_errors = release_tail_s, max_errors
        self._clock, self._sleep = clock, sleep
        self._pressed_at: float | None = None
        self._must_release = False
        self._errors = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.disabled = False

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="push-to-talk", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set() and not self.disabled:
            self.step()
            self._sleep(self._poll)

    def step(self) -> None:
        """One poll of the key (the thread calls this ~50 times a second)."""
        down = self._down()
        now = self._clock()
        if self._must_release:                    # after a timeout, wait for the key to come up
            self._must_release = down
            return
        if down and self._pressed_at is None:
            ok, _ = self._safe(self._rec.begin, "start listening")
            if not ok:
                self._must_release = down        # wait for the key to come up before trying again
                return
            self._pressed_at = now
            self._cue("start")
        elif self._pressed_at is not None and (not down or now - self._pressed_at >= self._max_hold):
            held = now - self._pressed_at
            self._pressed_at = None
            self._must_release = down
            self._sleep(self._tail)               # keep the mic open for the tail of the last word
            ok, text = self._safe(self._rec.finish, "get the recognized text")
            self._cue("stop")
            if not ok:
                return
            if held < self._min_hold:
                return                            # an accidental tap
            raw = " ".join(text.split())
            text = clean_transcript(text, self._names())
            if text and text != raw:
                self._status(f'VOICE     heard "{raw}" -> corrected to "{text}"')
            if text:
                self._on_text(text)
            else:
                self._status("VOICE     (heard nothing - hold the key while you speak)")

    def _safe(self, fn: Callable, what: str) -> tuple[bool, object]:
        try:
            result = fn()
            self._errors = 0
            return True, result
        except SpeechError as exc:
            self._errors += 1
            self._cue("error")
            self._status(f"VOICE     could not {what}: {exc}")
            if self._errors >= self._max_errors:
                self.disabled = True
                self._status("VOICE     too many errors, voice input is switched off "
                             "(typing still works)")
            return False, None


# --------------------------------------------------------------------------
# Stand-alone microphone test:  python -m f1engineer.stt
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m f1engineer.stt",
                                description="Test push-to-talk speech recognition.")
    p.add_argument("--key", default="f9", help="push-to-talk key (default f9)")
    p.add_argument("--culture", default="en-US", help="recognizer language (default en-US)")
    p.add_argument("--no-beep", action="store_true", help="no start/stop beeps")
    args = p.parse_args(argv)
    try:
        vk = parse_key(args.key)
        reader = windows_key_reader(vk)
        rec = WorkerRecognizer(windows_command(args.culture))
        print("Loading Windows speech recognition (the first time can take 10-20 seconds)...",
              flush=True)
        culture = rec.open()
    except SpeechError as exc:
        print(f"ERROR: {exc}")
        return 2
    if culture.lower() != args.culture.lower():
        print(f"Note: no {args.culture} recognizer installed; using {culture}.")
    print(f"Ready ({culture}). HOLD {args.key.upper()}, say a sentence, then RELEASE it.")
    print("Try: \"what's the gap to the driver behind\". Press Ctrl+C to quit.\n", flush=True)
    voice = VoiceInput(rec, reader, lambda t: print(f'heard: "{t}"', flush=True),
                       cue=None if args.no_beep else beep_cue)
    voice.start()
    try:
        while not voice.disabled:
            time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        voice.stop()
        rec.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
