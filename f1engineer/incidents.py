"""Turn raw penalty / retirement / collision data into plain-English sentences.

Pure functions, no state. The wording is deliberately honest about what the
game actually reports: it never says a car "crashed", only that it retired with
a reason, so "crashed out" is used for terminal damage only.
"""
from __future__ import annotations

from .rules import INFRINGEMENT_TYPES, label

# Infringements that involve a second car ("with <other>").
COLLISION_INFRINGEMENTS = {3, 4, 5, 6, 35}

# Friendlier wording for the infringements people care about most. Anything
# not listed falls back to the spec's own label (lower-cased).
REASONS: dict[int, str] = {
    3: "causing a big collision",
    4: "causing a small collision",
    5: "failing to hand back a position after a collision",
    6: "repeatedly failing to hand back positions after collisions",
    7: "corner cutting (gained time)",
    8: "corner cutting to overtake",
    9: "corner cutting to overtake (repeatedly)",
    25: "corner cutting",
    26: "exceeding track limits (running wide)",
    27: "exceeding track limits (minor time gain)",
    28: "exceeding track limits (significant time gain)",
    29: "exceeding track limits (extreme time gain)",
    30: "wall riding",
    31: "using a flashback",
    32: "resetting to the track",
    35: "colliding with the safety car",
    21: "multiple warnings",
}


def reason_text(infringement: int) -> str:
    return REASONS.get(infringement) or label(INFRINGEMENT_TYPES, infringement)


def penalty_sentence(who: str, penalty_type: int, infringement: int,
                     other: str | None = None, lap: int | None = None) -> str | None:
    """One sentence for a Penalty event, or None if it is not worth announcing.

    Disqualification (type 6) is handled separately by the tracker so it can be
    de-duplicated with the lap-data result status.
    """
    reason = reason_text(infringement)
    with_other = f" with {other}" if other and infringement in COLLISION_INFRINGEMENTS else ""
    tail = f" (lap {lap})" if lap else ""
    given = {0: "a drive-through penalty", 1: "a stop-go penalty",
             2: "a grid penalty", 4: "a time penalty"}
    if penalty_type in given:
        return f"{who} was given {given[penalty_type]} for {reason}{with_other}{tail}"
    if penalty_type == 5:
        return f"{who} received a warning for {reason}{with_other}{tail}"
    if penalty_type == 7:
        return f"{who} was removed from the formation lap for {reason}{tail}"
    if penalty_type == 9:
        return f"{who} was penalised under the tyre regulations ({reason}){tail}"
    if penalty_type in (10, 11, 14):
        extra = {11: " and the next lap", 14: " and the previous lap"}.get(penalty_type, "")
        return f"{who} had their lap{extra} deleted for {reason}{with_other}{tail}"
    if penalty_type in (12, 13, 15):
        extra = {13: " and the next lap", 15: " and the previous lap"}.get(penalty_type, "")
        return f"{who} had their lap{extra} deleted{tail}"
    if penalty_type == 3:
        return f"{who} has a penalty still to serve ({reason}){tail}"
    if penalty_type == 8:
        return f"{who} has been parked too long (timer running)"
    if penalty_type == 17:
        return f"{who} has a black flag timer running"
    if penalty_type == 16:   # "retired": the Retirement event announces this
        return None
    return f"{who} was given penalty type {penalty_type} for {reason}{with_other}{tail}"


def disqualified_sentence(who: str, infringement: int | None = None) -> str:
    base = f"{who} has been DISQUALIFIED"
    return base + (f" for {reason_text(infringement)}" if infringement is not None else "")


# Retirement reasons from the spec: 0 invalid, 1 retired, 2 finished, 3 terminal
# damage, 4 inactive, 5 not enough laps, 6 black flagged, 7 red flagged,
# 8 mechanical failure, 9 session skipped, 10 session simulated.
_RETIREMENTS = {
    1: "has retired from the race (DNF)",
    3: "has crashed out with terminal damage (DNF)",
    5: "did not complete enough laps to be classified",
    6: "has been black flagged and is out of the race (DNF)",
    7: "is out of the session because of the red flag",
    8: "has retired with a mechanical failure (DNF)",
}


def retirement_sentence(who: str, reason: int) -> str | None:
    text = _RETIREMENTS.get(reason)
    return f"{who} {text}" if text else None


def collision_sentence(a: str, b: str) -> str:
    return f"{a} and {b} collided"
