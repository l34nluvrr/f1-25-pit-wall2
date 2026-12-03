"""Human-readable labels for race rules, penalties and infringements.

Every table is transcribed from the F1 25 UDP specification (appendices and
struct comments). Unknown values print as "?(n)" instead of raising.
"""
from __future__ import annotations

from .protocol import SessionRules

OFF_ON = {0: "off", 1: "on"}

_RULE_TABLES: dict[str, dict[int, str]] = {
    "collisions": {0: "off", 1: "player-to-player off", 2: "on"},
    "corner_cutting_stringency": {0: "regular", 1: "strict"},
    "parc_ferme_rules": OFF_ON,
    "car_damage": {0: "off", 1: "reduced", 2: "standard", 3: "simulation"},
    "car_damage_rate": {0: "reduced", 1: "standard", 2: "simulation"},
    "safety_car": {0: "off", 1: "reduced", 2: "standard", 3: "increased"},
    "red_flags": {0: "off", 1: "reduced", 2: "standard", 3: "increased"},
    "formation_lap": OFF_ON,
    "race_starts": {0: "manual", 1: "assisted"},
    "tyre_temperature": {0: "surface only", 1: "surface & carcass"},
    "pit_lane_tyre_sim": {0: "on", 1: "off"},  # spec: 0 = On, 1 = Off
    "low_fuel_mode": {0: "easy", 1: "hard"},
    "surface_type": {0: "simplified", 1: "realistic"},
    "recovery_mode": {0: "none", 1: "flashbacks", 2: "auto-recovery"},
    "flashback_limit": {0: "low", 1: "medium", 2: "high", 3: "unlimited"},
    "equal_car_performance": OFF_ON,
    "pit_stop_experience": {0: "automatic", 1: "broadcast", 2: "immersive"},
}

GAME_MODES = {
    4: "Grand Prix '23", 5: "Time Trial", 6: "Splitscreen", 7: "Online Custom",
    15: "Online Weekly Event", 17: "Story Mode (Braking Point)",
    27: "My Team Career '25", 28: "Driver Career '25", 29: "Career '25 Online",
    30: "Challenge Career '25", 75: "Story Mode (APXGP)", 127: "Benchmark",
}
RULE_SETS = {0: "Practice & Qualifying", 1: "Race", 2: "Time Trial", 12: "Elimination"}
SESSION_LENGTHS = {0: "None", 2: "Very Short", 3: "Short", 4: "Medium",
                   5: "Medium Long", 6: "Long", 7: "Full"}
DRS_DISABLED_REASONS = {0: "wet track", 1: "safety car deployed", 2: "red flag",
                        3: "minimum lap not reached"}
SAFETY_CAR_TYPES = {0: "none", 1: "full safety car", 2: "virtual safety car",
                    3: "formation lap safety car"}
SAFETY_CAR_EVENTS = {0: "deployed", 1: "returning", 2: "returned", 3: "resume race"}

PENALTY_TYPES = {
    0: "drive through", 1: "stop go", 2: "grid penalty", 3: "penalty reminder",
    4: "time penalty", 5: "warning", 6: "disqualified",
    7: "removed from formation lap", 8: "parked too long timer",
    9: "tyre regulations", 10: "this lap invalidated",
    11: "this and next lap invalidated", 12: "this lap invalidated (no reason)",
    13: "this and next lap invalidated (no reason)",
    14: "this and previous lap invalidated",
    15: "this and previous lap invalidated (no reason)", 16: "retired",
    17: "black flag timer",
}

INFRINGEMENT_TYPES = {
    0: "blocking by slow driving", 1: "blocking by wrong way driving",
    2: "reversing off the start line", 3: "big collision", 4: "small collision",
    5: "collision, failed to hand back position (single)",
    6: "collision, failed to hand back position (multiple)",
    7: "corner cutting, gained time", 8: "corner cutting, overtake (single)",
    9: "corner cutting, overtake (multiple)", 10: "crossed pit exit lane",
    11: "ignoring blue flags", 12: "ignoring yellow flags",
    13: "ignoring drive through", 14: "too many drive throughs",
    15: "drive through reminder: serve within n laps",
    16: "drive through reminder: serve this lap", 17: "pit lane speeding",
    18: "parked for too long", 19: "ignoring tyre regulations",
    20: "too many penalties", 21: "multiple warnings",
    22: "approaching disqualification", 23: "tyre regulations (select single)",
    24: "tyre regulations (select multiple)", 25: "lap invalidated: corner cutting",
    26: "lap invalidated: running wide",
    27: "corner cutting, ran wide, gained time (minor)",
    28: "corner cutting, ran wide, gained time (significant)",
    29: "corner cutting, ran wide, gained time (extreme)",
    30: "lap invalidated: wall riding", 31: "lap invalidated: flashback used",
    32: "lap invalidated: reset to track", 33: "blocking the pitlane",
    34: "jump start", 35: "safety car to car collision",
    36: "safety car illegal overtake", 37: "safety car exceeding allowed pace",
    38: "virtual safety car exceeding allowed pace",
    39: "formation lap below allowed speed", 40: "formation lap parking",
    41: "retired: mechanical failure", 42: "retired: terminally damaged",
    43: "safety car falling too far back", 44: "black flag timer",
    45: "unserved stop go penalty", 46: "unserved drive through penalty",
    47: "engine component change", 48: "gearbox change", 49: "parc fermé change",
    50: "league grid penalty", 51: "retry penalty", 52: "illegal time gain",
    53: "mandatory pit stop", 54: "attribute assigned",
}


def label(table: dict[int, str], value: int) -> str:
    return table.get(value, f"?({value})")


def rule_label(field: str, value: int) -> str:
    return label(_RULE_TABLES[field], value)


def describe_rules(r: SessionRules, *, game_mode: int | None = None,
                   rule_set: int | None = None,
                   session_length: int | None = None) -> list[str]:
    """Return a few short, readable lines describing the rules in force."""
    lines: list[str] = []
    head = []
    if game_mode is not None:
        head.append(f"mode {label(GAME_MODES, game_mode)}")
    if rule_set is not None:
        head.append(f"ruleset {label(RULE_SETS, rule_set)}")
    if session_length is not None:
        head.append(f"length {label(SESSION_LENGTHS, session_length)}")
    if head:
        lines.append(" | ".join(head))
    lines.append(
        f"collisions {rule_label('collisions', r.collisions)}"
        f" | corner cutting {rule_label('corner_cutting_stringency', r.corner_cutting_stringency)}"
        f" | parc fermé {rule_label('parc_ferme_rules', r.parc_ferme_rules)}"
        f" | safety car {rule_label('safety_car', r.safety_car)}"
        f" | red flags {rule_label('red_flags', r.red_flags)}"
        f" | formation lap {rule_label('formation_lap', r.formation_lap)}")
    lines.append(
        f"car damage {rule_label('car_damage', r.car_damage)}"
        f" (rate {rule_label('car_damage_rate', r.car_damage_rate)})"
        f" | tyre temps {rule_label('tyre_temperature', r.tyre_temperature)}"
        f" | pit-lane tyre sim {rule_label('pit_lane_tyre_sim', r.pit_lane_tyre_sim)}"
        f" | race starts {rule_label('race_starts', r.race_starts)}"
        f" | low fuel mode {rule_label('low_fuel_mode', r.low_fuel_mode)}"
        f" | equal cars {rule_label('equal_car_performance', r.equal_car_performance)}")
    lines.append(
        f"recovery {rule_label('recovery_mode', r.recovery_mode)}"
        + (f" (flashbacks {rule_label('flashback_limit', r.flashback_limit)})"
           if r.recovery_mode == 1 else "")
        + f" | assists: steering {OFF_ON.get(r.steering_assist, '?')}"
        f", braking {r.braking_assist}, gearbox {r.gearbox_assist}"
        f", pit {OFF_ON.get(r.pit_assist, '?')}, ERS {OFF_ON.get(r.ers_assist, '?')}"
        f", DRS {OFF_ON.get(r.drs_assist, '?')}, racing line {r.dynamic_racing_line}")
    return lines
