"""Where learned track data (track maps, DRS zones) lives: a permanent folder OUTSIDE the program.

Updates come as a new folder each time, so anything saved inside the program folder is left behind.
The default is now a per-user folder that updates never touch:

    Windows : %LOCALAPPDATA%\\F1PitWall\\tracks
    others  : ~/.f1pitwall/tracks

Override with --data-dir or the F1_PITWALL_DATA environment variable.
On start-up, files from the older places (./track_data and ~/f1_data) are COPIED in, never overwriting
anything already saved, so tracks you drove before this update come with you.
"""
from __future__ import annotations

import logging
import os
import shutil

log = logging.getLogger("f1engineer.datadir")


def default_data_dir() -> str:
    env = os.environ.get("F1_PITWALL_DATA")
    if env:
        return env
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return os.path.join(base, "F1PitWall", "tracks")
    return os.path.join(os.path.expanduser("~"), ".f1pitwall", "tracks")


def legacy_dirs() -> list[str]:
    return [os.path.abspath("track_data"), os.path.join(os.path.expanduser("~"), "f1_data")]


def migrate(dest: str, sources: list[str] | None = None) -> int:
    """Copy track_*.json / map_*.json from old folders into dest if missing there. Returns files copied."""
    copied = 0
    for src in legacy_dirs() if sources is None else sources:
        if not os.path.isdir(src) or os.path.abspath(src) == os.path.abspath(dest):
            continue
        for name in sorted(os.listdir(src)):
            if not (name.endswith(".json") and name.startswith(("track_", "map_"))):
                continue
            target = os.path.join(dest, name)
            if os.path.exists(target):
                continue
            try:
                os.makedirs(dest, exist_ok=True)
                shutil.copy2(os.path.join(src, name), target)
                copied += 1
            except OSError as exc:
                log.warning("could not copy %s: %s", name, exc)
    return copied


def resolve(arg: str | None) -> str:
    """The folder to use. An explicit --data-dir is used as given (and still receives old files)."""
    dest = arg or default_data_dir()
    n = migrate(dest)
    if n:
        log.info("copied %d saved track file(s) from an older folder into %s", n, dest)
    return dest
