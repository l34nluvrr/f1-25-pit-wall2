"""F1 25 UDP protocol (packet format 2025).

Every layout in this file was transcribed from EA's "F1 25 Telemetry Output
Structures" and "Data Output from F1 25" documents, NOT carried over from
older games. All values are little-endian and packed (no padding).

The total size of every decoded packet is checked against the size EA
publishes when this module is imported (see _verify_layout_sizes), so a
wrong field in a layout fails loudly at start-up instead of producing
quietly-wrong numbers.

Wheel arrays are always ordered: 0=RL, 1=RR, 2=FL, 3=FR.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Callable

PACKET_FORMAT = 2025
MAX_CARS = 22
HEADER_SIZE = 29


class PacketId(IntEnum):
    MOTION = 0
    SESSION = 1
    LAP_DATA = 2
    EVENT = 3
    PARTICIPANTS = 4
    CAR_SETUPS = 5
    CAR_TELEMETRY = 6
    CAR_STATUS = 7
    FINAL_CLASSIFICATION = 8
    LOBBY_INFO = 9
    CAR_DAMAGE = 10
    SESSION_HISTORY = 11
    TYRE_SETS = 12
    MOTION_EX = 13
    TIME_TRIAL = 14
    LAP_POSITIONS = 15


# Total datagram size in bytes, as published by EA for format 2025.
EXPECTED_SIZE: dict[PacketId, int] = {
    PacketId.MOTION: 1349,
    PacketId.SESSION: 753,
    PacketId.LAP_DATA: 1285,
    PacketId.EVENT: 45,
    PacketId.PARTICIPANTS: 1284,
    PacketId.CAR_SETUPS: 1133,
    PacketId.CAR_TELEMETRY: 1352,
    PacketId.CAR_STATUS: 1239,
    PacketId.FINAL_CLASSIFICATION: 1042,
    PacketId.LOBBY_INFO: 954,
    PacketId.CAR_DAMAGE: 1041,
    PacketId.SESSION_HISTORY: 1460,
    PacketId.TYRE_SETS: 231,
    PacketId.MOTION_EX: 273,
    PacketId.TIME_TRIAL: 101,
    PacketId.LAP_POSITIONS: 1131,
}


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------
class ProtocolError(Exception):
    """Base class for everything that makes a datagram unusable."""


class TruncatedPacket(ProtocolError):
    pass


class UnsupportedFormat(ProtocolError):
    def __init__(self, header: "PacketHeader"):
        super().__init__(f"unsupported packet format {header.packet_format}")
        self.header = header
        self.packet_format = header.packet_format


class UnknownPacketId(ProtocolError):
    def __init__(self, packet_id: int):
        super().__init__(f"unknown packet id {packet_id}")
        self.packet_id = packet_id


class SizeMismatch(ProtocolError):
    def __init__(self, packet_id: PacketId, expected: int, actual: int):
        super().__init__(
            f"{packet_id.name} packet is {actual} bytes, expected {expected}"
        )
        self.packet_id = packet_id
        self.expected = expected
        self.actual = actual


# --------------------------------------------------------------------------
# Header (29 bytes)
# --------------------------------------------------------------------------
HEADER_STRUCT = struct.Struct("<HBBBBBQfIIBB")


@dataclass(frozen=True, slots=True)
class PacketHeader:
    packet_format: int
    game_year: int
    game_major_version: int
    game_minor_version: int
    packet_version: int
    packet_id: int
    session_uid: int
    session_time: float
    frame_identifier: int
    overall_frame_identifier: int  # does not go backwards after a flashback
    player_car_index: int
    secondary_player_car_index: int  # 255 if no second player


def parse_header(data: bytes) -> PacketHeader:
    if len(data) < HEADER_SIZE:
        raise TruncatedPacket(f"{len(data)} bytes is shorter than the 29-byte header")
    return PacketHeader(*HEADER_STRUCT.unpack_from(data, 0))


# --------------------------------------------------------------------------
# Decoded bodies
# --------------------------------------------------------------------------
def _ms(ms_part: int, minutes_part: int) -> int:
    return ms_part + minutes_part * 60_000


# ---- Car telemetry -------------------------------------------------------
CAR_TELEMETRY_STRUCT = struct.Struct("<HfffBbHBBH4H4B4BH4f4B")  # 60 bytes
_CAR_TELEMETRY_TAIL = struct.Struct("<BBb")


@dataclass(frozen=True, slots=True)
class CarTelemetry:
    speed_kph: int
    throttle: float  # 0..1
    steer: float  # -1 (left) .. 1 (right)
    brake: float  # 0..1
    clutch: int  # 0..100
    gear: int  # -1=R, 0=N, 1..8
    engine_rpm: int
    drs: bool
    rev_lights_percent: int
    brakes_temp_c: tuple[int, ...]  # RL, RR, FL, FR
    tyres_surface_temp_c: tuple[int, ...]
    tyres_inner_temp_c: tuple[int, ...]
    engine_temp_c: int
    tyres_pressure_psi: tuple[float, ...]
    surface_type: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class PacketCarTelemetry:
    cars: tuple[CarTelemetry, ...]
    mfd_panel_index: int
    mfd_panel_index_secondary: int
    suggested_gear: int


def _decode_car_telemetry(data: bytes) -> PacketCarTelemetry:
    size = CAR_TELEMETRY_STRUCT.size
    cars = []
    for i in range(MAX_CARS):
        v = CAR_TELEMETRY_STRUCT.unpack_from(data, HEADER_SIZE + i * size)
        cars.append(
            CarTelemetry(
                speed_kph=v[0], throttle=v[1], steer=v[2], brake=v[3],
                clutch=v[4], gear=v[5], engine_rpm=v[6], drs=bool(v[7]),
                rev_lights_percent=v[8], brakes_temp_c=v[10:14],
                tyres_surface_temp_c=v[14:18], tyres_inner_temp_c=v[18:22],
                engine_temp_c=v[22], tyres_pressure_psi=v[23:27],
                surface_type=v[27:31],
            )
        )
    tail = _CAR_TELEMETRY_TAIL.unpack_from(data, HEADER_SIZE + MAX_CARS * size)
    return PacketCarTelemetry(tuple(cars), *tail)


# ---- Motion --------------------------------------------------------------
# Per car: world position (x, y, z) in metres, world velocity (x, y, z) in m/s,
# forward and right direction vectors (int16, normalised), g-forces (lateral,
# longitudinal, vertical) and yaw / pitch / roll in radians. 22 x 60 bytes.
# (EA moved the player-only suspension arrays to the separate Motion Ex packet.)
CAR_MOTION_STRUCT = struct.Struct("<6f6h6f")  # 60 bytes


@dataclass(frozen=True, slots=True)
class CarMotion:
    x: float          # world position, metres. y is height; the track lies in x / z
    y: float
    z: float
    vx: float         # world velocity, m/s
    vy: float
    vz: float
    g_lateral: float
    g_longitudinal: float
    g_vertical: float
    yaw: float        # radians
    pitch: float
    roll: float

    @property
    def speed_ms(self) -> float:
        return (self.vx * self.vx + self.vz * self.vz) ** 0.5


@dataclass(frozen=True, slots=True)
class PacketMotion:
    cars: tuple[CarMotion, ...]


def _decode_motion(data: bytes) -> PacketMotion:
    size = CAR_MOTION_STRUCT.size
    cars = []
    for i in range(MAX_CARS):
        v = CAR_MOTION_STRUCT.unpack_from(data, HEADER_SIZE + i * size)
        cars.append(CarMotion(x=v[0], y=v[1], z=v[2], vx=v[3], vy=v[4], vz=v[5],
                              g_lateral=v[12], g_longitudinal=v[13], g_vertical=v[14],
                              yaw=v[15], pitch=v[16], roll=v[17]))
    return PacketMotion(tuple(cars))


# ---- Car status ----------------------------------------------------------
CAR_STATUS_STRUCT =struct.Struct("<BBBBBfffHHBBHBBBbfffBfffB")  # 55 bytes


@dataclass(frozen=True, slots=True)
class CarStatus:
    traction_control: int
    anti_lock_brakes: bool
    fuel_mix: int  # 0 lean, 1 standard, 2 rich, 3 max
    front_brake_bias: int
    pit_limiter_on: bool
    fuel_in_tank: float
    fuel_capacity: float
    fuel_remaining_laps: float
    max_rpm: int
    idle_rpm: int
    max_gears: int
    drs_allowed: bool
    drs_activation_distance_m: int
    actual_tyre_compound: int
    visual_tyre_compound: int
    tyres_age_laps: int
    fia_flag: int  # -1 unknown, 0 none, 1 green, 2 blue, 3 yellow
    engine_power_ice_w: float
    engine_power_mguk_w: float
    ers_store_energy_j: float
    ers_deploy_mode: int  # 0 none, 1 medium, 2 hotlap, 3 overtake
    ers_harvested_mguk_j: float
    ers_harvested_mguh_j: float
    ers_deployed_this_lap_j: float
    network_paused: bool


@dataclass(frozen=True, slots=True)
class PacketCarStatus:
    cars: tuple[CarStatus, ...]


def _decode_car_status(data: bytes) -> PacketCarStatus:
    size = CAR_STATUS_STRUCT.size
    cars = []
    for i in range(MAX_CARS):
        v = CAR_STATUS_STRUCT.unpack_from(data, HEADER_SIZE + i * size)
        cars.append(
            CarStatus(
                traction_control=v[0], anti_lock_brakes=bool(v[1]), fuel_mix=v[2],
                front_brake_bias=v[3], pit_limiter_on=bool(v[4]),
                fuel_in_tank=v[5], fuel_capacity=v[6], fuel_remaining_laps=v[7],
                max_rpm=v[8], idle_rpm=v[9], max_gears=v[10],
                drs_allowed=bool(v[11]), drs_activation_distance_m=v[12],
                actual_tyre_compound=v[13], visual_tyre_compound=v[14],
                tyres_age_laps=v[15], fia_flag=v[16], engine_power_ice_w=v[17],
                engine_power_mguk_w=v[18], ers_store_energy_j=v[19],
                ers_deploy_mode=v[20], ers_harvested_mguk_j=v[21],
                ers_harvested_mguh_j=v[22], ers_deployed_this_lap_j=v[23],
                network_paused=bool(v[24]),
            )
        )
    return PacketCarStatus(tuple(cars))


# ---- Car damage ----------------------------------------------------------
CAR_DAMAGE_STRUCT = struct.Struct("<4f4B4B4B6B2B2B6B2B")  # 46 bytes


@dataclass(frozen=True, slots=True)
class CarDamage:
    tyres_wear_pct: tuple[float, ...]  # RL, RR, FL, FR
    tyres_damage_pct: tuple[int, ...]
    brakes_damage_pct: tuple[int, ...]
    tyre_blisters_pct: tuple[int, ...]
    front_left_wing_pct: int
    front_right_wing_pct: int
    rear_wing_pct: int
    floor_pct: int
    diffuser_pct: int
    sidepod_pct: int
    drs_fault: bool
    ers_fault: bool
    gearbox_pct: int
    engine_pct: int
    engine_mguh_wear_pct: int
    engine_es_wear_pct: int
    engine_ce_wear_pct: int
    engine_ice_wear_pct: int
    engine_mguk_wear_pct: int
    engine_tc_wear_pct: int
    engine_blown: bool
    engine_seized: bool


@dataclass(frozen=True, slots=True)
class PacketCarDamage:
    cars: tuple[CarDamage, ...]


def _decode_car_damage(data: bytes) -> PacketCarDamage:
    size = CAR_DAMAGE_STRUCT.size
    cars = []
    for i in range(MAX_CARS):
        v = CAR_DAMAGE_STRUCT.unpack_from(data, HEADER_SIZE + i * size)
        cars.append(
            CarDamage(
                tyres_wear_pct=v[0:4], tyres_damage_pct=v[4:8],
                brakes_damage_pct=v[8:12], tyre_blisters_pct=v[12:16],
                front_left_wing_pct=v[16], front_right_wing_pct=v[17],
                rear_wing_pct=v[18], floor_pct=v[19], diffuser_pct=v[20],
                sidepod_pct=v[21], drs_fault=bool(v[22]), ers_fault=bool(v[23]),
                gearbox_pct=v[24], engine_pct=v[25], engine_mguh_wear_pct=v[26],
                engine_es_wear_pct=v[27], engine_ce_wear_pct=v[28],
                engine_ice_wear_pct=v[29], engine_mguk_wear_pct=v[30],
                engine_tc_wear_pct=v[31], engine_blown=bool(v[32]),
                engine_seized=bool(v[33]),
            )
        )
    return PacketCarDamage(tuple(cars))


# ---- Lap data ------------------------------------------------------------
LAP_DATA_STRUCT = struct.Struct("<IIHBHBHBHBfff15BHHBfB")  # 57 bytes
_LAP_DATA_TAIL = struct.Struct("<BB")


@dataclass(frozen=True, slots=True)
class LapData:
    last_lap_ms: int
    current_lap_ms: int
    sector1_ms: int
    sector2_ms: int
    delta_to_car_in_front_ms: int
    delta_to_leader_ms: int
    lap_distance_m: float
    total_distance_m: float
    safety_car_delta_s: float
    position: int
    lap_number: int
    pit_status: int  # 0 none, 1 pitting, 2 in pit area
    num_pit_stops: int
    sector: int  # 0, 1, 2 (= sectors 1..3)
    current_lap_invalid: bool
    penalties_s: int
    total_warnings: int
    corner_cutting_warnings: int
    unserved_drive_through: int
    unserved_stop_go: int
    grid_position: int
    driver_status: int
    result_status: int
    pit_lane_timer_active: bool
    pit_lane_time_ms: int
    pit_stop_timer_ms: int
    pit_stop_should_serve_penalty: bool
    speed_trap_kph: float
    speed_trap_lap: int  # 255 = not set


@dataclass(frozen=True, slots=True)
class PacketLapData:
    cars: tuple[LapData, ...]
    time_trial_pb_car_idx: int
    time_trial_rival_car_idx: int


def _decode_lap_data(data: bytes) -> PacketLapData:
    size = LAP_DATA_STRUCT.size
    cars = []
    for i in range(MAX_CARS):
        v = LAP_DATA_STRUCT.unpack_from(data, HEADER_SIZE + i * size)
        cars.append(
            LapData(
                last_lap_ms=v[0], current_lap_ms=v[1],
                sector1_ms=_ms(v[2], v[3]), sector2_ms=_ms(v[4], v[5]),
                delta_to_car_in_front_ms=_ms(v[6], v[7]),
                delta_to_leader_ms=_ms(v[8], v[9]),
                lap_distance_m=v[10], total_distance_m=v[11],
                safety_car_delta_s=v[12], position=v[13], lap_number=v[14],
                pit_status=v[15], num_pit_stops=v[16], sector=v[17],
                current_lap_invalid=bool(v[18]), penalties_s=v[19],
                total_warnings=v[20], corner_cutting_warnings=v[21],
                unserved_drive_through=v[22], unserved_stop_go=v[23],
                grid_position=v[24], driver_status=v[25], result_status=v[26],
                pit_lane_timer_active=bool(v[27]), pit_lane_time_ms=v[28],
                pit_stop_timer_ms=v[29],
                pit_stop_should_serve_penalty=bool(v[30]),
                speed_trap_kph=v[31], speed_trap_lap=v[32],
            )
        )
    tail = _LAP_DATA_TAIL.unpack_from(data, HEADER_SIZE + MAX_CARS * size)
    return PacketLapData(tuple(cars), *tail)


# ---- Participants --------------------------------------------------------
PARTICIPANT_STRUCT = struct.Struct("<7B32sBBHBB12B")  # 57 bytes
_COUNT = struct.Struct("<B")


@dataclass(frozen=True, slots=True)
class Participant:
    ai_controlled: bool
    driver_id: int
    network_id: int
    team_id: int
    my_team: bool
    race_number: int
    nationality: int
    name: str
    telemetry_public: bool
    show_online_names: bool
    tech_level: int
    platform: int  # 1 Steam, 3 PlayStation, 4 Xbox, 6 Origin, 255 unknown
    livery_colours: tuple[tuple[int, int, int], ...]


@dataclass(frozen=True, slots=True)
class PacketParticipants:
    num_active_cars: int
    participants: tuple[Participant, ...]


def _decode_participants(data: bytes) -> PacketParticipants:
    (num_active,) = _COUNT.unpack_from(data, HEADER_SIZE)
    base = HEADER_SIZE + 1
    size = PARTICIPANT_STRUCT.size
    out = []
    for i in range(MAX_CARS):
        v = PARTICIPANT_STRUCT.unpack_from(data, base + i * size)
        name = v[7].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        n_colours = min(v[12], 4)
        raw = v[13:25]
        colours = tuple(tuple(raw[j * 3: j * 3 + 3]) for j in range(n_colours))
        out.append(
            Participant(
                ai_controlled=bool(v[0]), driver_id=v[1], network_id=v[2],
                team_id=v[3], my_team=bool(v[4]), race_number=v[5],
                nationality=v[6], name=name, telemetry_public=bool(v[8]),
                show_online_names=bool(v[9]), tech_level=v[10], platform=v[11],
                livery_colours=colours,
            )
        )
    return PacketParticipants(num_active, tuple(out))


# ---- Session -------------------------------------------------------------
_SESSION_HEAD = struct.Struct("<BbbBHBbBHHBBBBBB")  # 19 bytes
_MARSHAL_ZONE = struct.Struct("<fb")  # 5 bytes, x21
_SESSION_MID = struct.Struct("<BBB")
_FORECAST = struct.Struct("<BBBbbbbB")  # 8 bytes, x64
_SESSION_TAIL = struct.Struct("<BB3I14BI8B24BB12Bff")  # 85 bytes
MAX_MARSHAL_ZONES = 21
MAX_FORECAST_SAMPLES = 64


@dataclass(frozen=True, slots=True)
class WeatherForecastSample:
    session_type: int
    time_offset_min: int
    weather: int
    track_temp_c: int
    track_temp_change: int
    air_temp_c: int
    air_temp_change: int
    rain_percentage: int


@dataclass(frozen=True, slots=True)
class SessionRules:
    """Rule / assist settings from the tail of the Session packet (raw spec values)."""
    steering_assist: int
    braking_assist: int
    gearbox_assist: int
    pit_assist: int
    pit_release_assist: int
    ers_assist: int
    drs_assist: int
    dynamic_racing_line: int
    dynamic_racing_line_type: int
    equal_car_performance: int
    recovery_mode: int
    flashback_limit: int
    surface_type: int
    low_fuel_mode: int
    race_starts: int
    tyre_temperature: int
    pit_lane_tyre_sim: int
    car_damage: int
    car_damage_rate: int
    collisions: int
    collisions_off_first_lap_only: int
    mp_unsafe_pit_release: int
    mp_off_for_griefing: int
    corner_cutting_stringency: int
    parc_ferme_rules: int
    pit_stop_experience: int
    safety_car: int
    safety_car_experience: int
    formation_lap: int
    formation_lap_experience: int
    red_flags: int


@dataclass(frozen=True, slots=True)
class PacketSession:
    weather: int
    track_temp_c: int
    air_temp_c: int
    total_laps: int
    track_length_m: int
    session_type: int
    track_id: int
    formula: int
    session_time_left_s: int
    session_duration_s: int
    pit_speed_limit_kph: int
    game_paused: bool
    is_spectating: bool
    spectator_car_index: int
    marshal_zones: tuple[tuple[float, int], ...]  # (start fraction, flag)
    safety_car_status: int  # 0 none, 1 full, 2 virtual, 3 formation lap
    network_game: bool
    forecast: tuple[WeatherForecastSample, ...]
    forecast_accuracy: int
    ai_difficulty: int
    season_link_id: int
    weekend_link_id: int
    session_link_id: int
    pit_window_ideal_lap: int
    pit_window_latest_lap: int
    pit_rejoin_position: int
    game_mode: int
    rule_set: int
    time_of_day_min: int
    session_length: int
    num_safety_car_periods: int
    num_virtual_safety_car_periods: int
    num_red_flag_periods: int
    weekend_structure: tuple[int, ...]
    sector2_lap_distance_start_m: float
    sector3_lap_distance_start_m: float
    rules: SessionRules


def _decode_session(data: bytes) -> PacketSession:
    off = HEADER_SIZE
    h = _SESSION_HEAD.unpack_from(data, off)
    off += _SESSION_HEAD.size
    num_marshal = min(h[15], MAX_MARSHAL_ZONES)
    marshal = tuple(
        _MARSHAL_ZONE.unpack_from(data, off + i * _MARSHAL_ZONE.size)
        for i in range(num_marshal)
    )
    off += MAX_MARSHAL_ZONES * _MARSHAL_ZONE.size
    safety_car, network_game, num_forecast = _SESSION_MID.unpack_from(data, off)
    off += _SESSION_MID.size
    num_forecast = min(num_forecast, MAX_FORECAST_SAMPLES)
    forecast = tuple(
        WeatherForecastSample(*_FORECAST.unpack_from(data, off + i * _FORECAST.size))
        for i in range(num_forecast)
    )
    off += MAX_FORECAST_SAMPLES * _FORECAST.size
    t = _SESSION_TAIL.unpack_from(data, off)
    num_weekend = min(t[52], 12)
    return PacketSession(
        weather=h[0], track_temp_c=h[1], air_temp_c=h[2], total_laps=h[3],
        track_length_m=h[4], session_type=h[5], track_id=h[6], formula=h[7],
        session_time_left_s=h[8], session_duration_s=h[9],
        pit_speed_limit_kph=h[10], game_paused=bool(h[11]),
        is_spectating=bool(h[12]), spectator_car_index=h[13],
        marshal_zones=marshal, safety_car_status=safety_car,
        network_game=bool(network_game), forecast=forecast,
        forecast_accuracy=t[0], ai_difficulty=t[1], season_link_id=t[2],
        weekend_link_id=t[3], session_link_id=t[4], pit_window_ideal_lap=t[5],
        pit_window_latest_lap=t[6], pit_rejoin_position=t[7], game_mode=t[17],
        rule_set=t[18], time_of_day_min=t[19], session_length=t[20],
        num_safety_car_periods=t[25], num_virtual_safety_car_periods=t[26],
        num_red_flag_periods=t[27], weekend_structure=tuple(t[53:53 + num_weekend]),
        sector2_lap_distance_start_m=t[65], sector3_lap_distance_start_m=t[66],
        rules=SessionRules(
            steering_assist=t[8], braking_assist=t[9], gearbox_assist=t[10],
            pit_assist=t[11], pit_release_assist=t[12], ers_assist=t[13],
            drs_assist=t[14], dynamic_racing_line=t[15], dynamic_racing_line_type=t[16],
            equal_car_performance=t[28], recovery_mode=t[29], flashback_limit=t[30],
            surface_type=t[31], low_fuel_mode=t[32], race_starts=t[33],
            tyre_temperature=t[34], pit_lane_tyre_sim=t[35], car_damage=t[36],
            car_damage_rate=t[37], collisions=t[38], collisions_off_first_lap_only=t[39],
            mp_unsafe_pit_release=t[40], mp_off_for_griefing=t[41],
            corner_cutting_stringency=t[42], parc_ferme_rules=t[43],
            pit_stop_experience=t[44], safety_car=t[45], safety_car_experience=t[46],
            formation_lap=t[47], formation_lap_experience=t[48], red_flags=t[49],
        ),
    )


# ---- Event ---------------------------------------------------------------
EVENT_CODE_OFFSET = HEADER_SIZE
EVENT_DETAILS_OFFSET = HEADER_SIZE + 4

# code -> (struct format, field names). The details union is 12 bytes.
EVENT_DETAIL_FORMATS: dict[str, tuple[str, tuple[str, ...]]] = {
    "SSTA": ("<", ()),
    "SEND": ("<", ()),
    "FTLP": ("<Bf", ("vehicle_idx", "lap_time_s")),
    "RTMT": ("<BB", ("vehicle_idx", "reason")),
    "DRSE": ("<", ()),
    "DRSD": ("<B", ("reason",)),
    "TMPT": ("<B", ("vehicle_idx",)),
    "CHQF": ("<", ()),
    "RCWN": ("<B", ("vehicle_idx",)),
    "PENA": ("<7B", ("penalty_type", "infringement_type", "vehicle_idx",
                     "other_vehicle_idx", "time_s", "lap_num", "places_gained")),
    "SPTP": ("<BfBBBf", ("vehicle_idx", "speed_kph", "is_overall_fastest",
                         "is_driver_fastest", "fastest_vehicle_idx",
                         "fastest_speed_kph")),
    "STLG": ("<B", ("num_lights",)),
    "LGOT": ("<", ()),
    "DTSV": ("<B", ("vehicle_idx",)),
    "SGSV": ("<Bf", ("vehicle_idx", "stop_time_s")),
    "FLBK": ("<If", ("flashback_frame_identifier", "flashback_session_time")),
    "BUTN": ("<I", ("button_status",)),
    "RDFL": ("<", ()),
    "OVTK": ("<BB", ("overtaking_vehicle_idx", "being_overtaken_vehicle_idx")),
    "SCAR": ("<BB", ("safety_car_type", "event_type")),
    "COLL": ("<BB", ("vehicle1_idx", "vehicle2_idx")),
}


@dataclass(frozen=True, slots=True)
class PacketEvent:
    code: str
    details: dict[str, Any]


def _decode_event(data: bytes) -> PacketEvent:
    code = data[EVENT_CODE_OFFSET:EVENT_CODE_OFFSET + 4].decode("ascii", errors="replace")
    fmt, names = EVENT_DETAIL_FORMATS.get(code, ("<", ()))
    values = struct.unpack_from(fmt, data, EVENT_DETAILS_OFFSET) if names else ()
    return PacketEvent(code, dict(zip(names, values)))


# ---- Final classification ------------------------------------------------
FINAL_CLASSIFICATION_STRUCT = struct.Struct("<7BId3B8B8B8B")  # 46 bytes


@dataclass(frozen=True, slots=True)
class FinalClassificationEntry:
    position: int
    num_laps: int
    grid_position: int
    points: int
    num_pit_stops: int
    result_status: int
    result_reason: int
    best_lap_ms: int
    total_race_time_s: float  # without penalties
    penalties_time_s: int
    num_penalties: int
    tyre_stints_actual: tuple[int, ...]
    tyre_stints_visual: tuple[int, ...]
    tyre_stints_end_laps: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class PacketFinalClassification:
    num_cars: int
    entries: tuple[FinalClassificationEntry, ...]


def _decode_final_classification(data: bytes) -> PacketFinalClassification:
    (num_cars,) = _COUNT.unpack_from(data, HEADER_SIZE)
    base = HEADER_SIZE + 1
    size = FINAL_CLASSIFICATION_STRUCT.size
    entries = []
    for i in range(MAX_CARS):
        v = FINAL_CLASSIFICATION_STRUCT.unpack_from(data, base + i * size)
        n = min(v[11], 8)
        entries.append(
            FinalClassificationEntry(
                position=v[0], num_laps=v[1], grid_position=v[2], points=v[3],
                num_pit_stops=v[4], result_status=v[5], result_reason=v[6],
                best_lap_ms=v[7], total_race_time_s=v[8], penalties_time_s=v[9],
                num_penalties=v[10], tyre_stints_actual=v[12:12 + n],
                tyre_stints_visual=v[20:20 + n], tyre_stints_end_laps=v[28:28 + n],
            )
        )
    return PacketFinalClassification(num_cars, tuple(entries))


# ---- Session history -----------------------------------------------------
_HISTORY_HEAD = struct.Struct("<7B")
_LAP_HISTORY = struct.Struct("<IHBHBHBB")  # 14 bytes, x100
_STINT_HISTORY = struct.Struct("<BBB")  # 3 bytes, x8
MAX_LAPS_IN_HISTORY = 100
MAX_TYRE_STINTS = 8


@dataclass(frozen=True, slots=True)
class LapHistoryEntry:
    lap_time_ms: int
    sector1_ms: int
    sector2_ms: int
    sector3_ms: int
    lap_valid: bool
    sector1_valid: bool
    sector2_valid: bool
    sector3_valid: bool


@dataclass(frozen=True, slots=True)
class TyreStintHistoryEntry:
    end_lap: int  # 255 = current tyre
    actual_compound: int
    visual_compound: int


@dataclass(frozen=True, slots=True)
class PacketSessionHistory:
    car_idx: int
    num_laps: int  # includes the current partial lap
    num_tyre_stints: int
    best_lap_num: int
    best_sector1_lap_num: int
    best_sector2_lap_num: int
    best_sector3_lap_num: int
    laps: tuple[LapHistoryEntry, ...]
    stints: tuple[TyreStintHistoryEntry, ...]


def _decode_session_history(data: bytes) -> PacketSessionHistory:
    h = _HISTORY_HEAD.unpack_from(data, HEADER_SIZE)
    base = HEADER_SIZE + _HISTORY_HEAD.size
    num_laps = min(h[1], MAX_LAPS_IN_HISTORY)
    laps = []
    for i in range(num_laps):
        v = _LAP_HISTORY.unpack_from(data, base + i * _LAP_HISTORY.size)
        flags = v[7]
        laps.append(
            LapHistoryEntry(
                lap_time_ms=v[0], sector1_ms=_ms(v[1], v[2]),
                sector2_ms=_ms(v[3], v[4]), sector3_ms=_ms(v[5], v[6]),
                lap_valid=bool(flags & 0x01), sector1_valid=bool(flags & 0x02),
                sector2_valid=bool(flags & 0x04), sector3_valid=bool(flags & 0x08),
            )
        )
    stint_base = base + MAX_LAPS_IN_HISTORY * _LAP_HISTORY.size
    num_stints = min(h[2], MAX_TYRE_STINTS)
    stints = tuple(
        TyreStintHistoryEntry(*_STINT_HISTORY.unpack_from(data, stint_base + i * 3))
        for i in range(num_stints)
    )
    return PacketSessionHistory(h[0], h[1], h[2], h[3], h[4], h[5], h[6],
                                tuple(laps), stints)


# ---- Tyre sets -----------------------------------------------------------
TYRE_SET_STRUCT = struct.Struct("<7BhB")  # 10 bytes, x20
NUM_TYRE_SETS = 20  # 13 dry + 7 wet


@dataclass(frozen=True, slots=True)
class TyreSet:
    actual_compound: int
    visual_compound: int
    wear_pct: int
    available: bool
    recommended_session: int
    life_span_laps: int
    usable_life_laps: int
    lap_delta_time_ms: int
    fitted: bool


@dataclass(frozen=True, slots=True)
class PacketTyreSets:
    car_idx: int
    sets: tuple[TyreSet, ...]
    fitted_idx: int


def _decode_tyre_sets(data: bytes) -> PacketTyreSets:
    (car_idx,) = _COUNT.unpack_from(data, HEADER_SIZE)
    base = HEADER_SIZE + 1
    sets = []
    for i in range(NUM_TYRE_SETS):
        v = TYRE_SET_STRUCT.unpack_from(data, base + i * TYRE_SET_STRUCT.size)
        sets.append(
            TyreSet(v[0], v[1], v[2], bool(v[3]), v[4], v[5], v[6], v[7], bool(v[8]))
        )
    (fitted_idx,) = _COUNT.unpack_from(data, base + NUM_TYRE_SETS * TYRE_SET_STRUCT.size)
    return PacketTyreSets(car_idx, tuple(sets), fitted_idx)


# --------------------------------------------------------------------------
# Layout self-check (runs at import)
# --------------------------------------------------------------------------
def _verify_layout_sizes() -> None:
    n = MAX_CARS
    computed = {
        PacketId.MOTION: HEADER_SIZE + n * CAR_MOTION_STRUCT.size,
        PacketId.SESSION: HEADER_SIZE + _SESSION_HEAD.size
        + MAX_MARSHAL_ZONES * _MARSHAL_ZONE.size + _SESSION_MID.size
        + MAX_FORECAST_SAMPLES * _FORECAST.size + _SESSION_TAIL.size,
        PacketId.LAP_DATA: HEADER_SIZE + n * LAP_DATA_STRUCT.size + _LAP_DATA_TAIL.size,
        PacketId.EVENT: HEADER_SIZE + 4 + 12,
        PacketId.PARTICIPANTS: HEADER_SIZE + 1 + n * PARTICIPANT_STRUCT.size,
        PacketId.CAR_TELEMETRY: HEADER_SIZE + n * CAR_TELEMETRY_STRUCT.size
        + _CAR_TELEMETRY_TAIL.size,
        PacketId.CAR_STATUS: HEADER_SIZE + n * CAR_STATUS_STRUCT.size,
        PacketId.FINAL_CLASSIFICATION: HEADER_SIZE + 1
        + n * FINAL_CLASSIFICATION_STRUCT.size,
        PacketId.CAR_DAMAGE: HEADER_SIZE + n * CAR_DAMAGE_STRUCT.size,
        PacketId.SESSION_HISTORY: HEADER_SIZE + _HISTORY_HEAD.size
        + MAX_LAPS_IN_HISTORY * _LAP_HISTORY.size
        + MAX_TYRE_STINTS * _STINT_HISTORY.size,
        PacketId.TYRE_SETS: HEADER_SIZE + 1 + NUM_TYRE_SETS * TYRE_SET_STRUCT.size + 1,
    }
    if HEADER_STRUCT.size != HEADER_SIZE:
        raise RuntimeError(f"header layout is {HEADER_STRUCT.size} bytes, expected 29")
    for pid, size in computed.items():
        if size != EXPECTED_SIZE[pid]:
            raise RuntimeError(
                f"layout for {pid.name} adds up to {size} bytes but EA's "
                f"F1 25 spec says {EXPECTED_SIZE[pid]}"
            )


_verify_layout_sizes()

_DECODERS: dict[PacketId, Callable[[bytes], Any]] = {
    PacketId.MOTION: _decode_motion,
    PacketId.SESSION: _decode_session,
    PacketId.LAP_DATA: _decode_lap_data,
    PacketId.EVENT: _decode_event,
    PacketId.PARTICIPANTS: _decode_participants,
    PacketId.CAR_TELEMETRY: _decode_car_telemetry,
    PacketId.CAR_STATUS: _decode_car_status,
    PacketId.FINAL_CLASSIFICATION: _decode_final_classification,
    PacketId.CAR_DAMAGE: _decode_car_damage,
    PacketId.SESSION_HISTORY: _decode_session_history,
    PacketId.TYRE_SETS: _decode_tyre_sets,
}
# Recognised and size-checked, but not decoded yet (added in later stages if
# needed): CAR_SETUPS, LOBBY_INFO, MOTION_EX, TIME_TRIAL, LAP_POSITIONS.


@dataclass(frozen=True, slots=True)
class Packet:
    header: PacketHeader
    packet_id: PacketId
    body: Any  # one of the Packet* dataclasses above, or None if not decoded
    size: int


def decode_packet(data: bytes) -> Packet:
    """Validate and decode one UDP datagram. Raises ProtocolError subclasses."""
    header = parse_header(data)
    if header.packet_format != PACKET_FORMAT:
        raise UnsupportedFormat(header)
    try:
        packet_id = PacketId(header.packet_id)
    except ValueError:
        raise UnknownPacketId(header.packet_id) from None
    expected = EXPECTED_SIZE[packet_id]
    if len(data) != expected:
        raise SizeMismatch(packet_id, expected, len(data))
    decoder = _DECODERS.get(packet_id)
    body = decoder(data) if decoder else None
    return Packet(header, packet_id, body, len(data))


# --------------------------------------------------------------------------
# Lookup tables (from the F1 25 appendices). Unknown ids print as "?(id)".
# --------------------------------------------------------------------------
def lookup(table: dict[int, str], key: int) -> str:
    return table.get(key, f"?({key})")


TRACKS = {
    0: "Melbourne", 2: "Shanghai", 3: "Sakhir", 4: "Catalunya", 5: "Monaco",
    6: "Montreal", 7: "Silverstone", 9: "Hungaroring", 10: "Spa", 11: "Monza",
    12: "Singapore", 13: "Suzuka", 14: "Abu Dhabi", 15: "Texas", 16: "Brazil",
    17: "Austria", 19: "Mexico", 20: "Baku", 26: "Zandvoort", 27: "Imola",
    29: "Jeddah", 30: "Miami", 31: "Las Vegas", 32: "Losail",
    39: "Silverstone (Rev)", 40: "Austria (Rev)", 41: "Zandvoort (Rev)",
}
SESSION_TYPES = {
    0: "Unknown", 1: "Practice 1", 2: "Practice 2", 3: "Practice 3",
    4: "Short Practice", 5: "Qualifying 1", 6: "Qualifying 2",
    7: "Qualifying 3", 8: "Short Qualifying", 9: "One-Shot Qualifying",
    10: "Sprint Shootout 1", 11: "Sprint Shootout 2", 12: "Sprint Shootout 3",
    13: "Short Sprint Shootout", 14: "One-Shot Sprint Shootout", 15: "Race",
    16: "Race 2", 17: "Race 3", 18: "Time Trial",
}
WEATHER = {0: "clear", 1: "light cloud", 2: "overcast", 3: "light rain",
           4: "heavy rain", 5: "storm"}
SAFETY_CAR = {0: "none", 1: "full SC", 2: "VSC", 3: "formation lap"}
PIT_STATUS = {0: "track", 1: "pitting", 2: "in pit"}
DRIVER_STATUS = {0: "garage", 1: "flying lap", 2: "in lap", 3: "out lap",
                 4: "on track"}
RESULT_STATUS = {0: "invalid", 1: "inactive", 2: "active", 3: "finished",
                 4: "DNF", 5: "DSQ", 6: "not classified", 7: "retired"}
FUEL_MIX = {0: "lean", 1: "standard", 2: "rich", 3: "max"}
ERS_MODE = {0: "none", 1: "medium", 2: "hotlap", 3: "overtake"}
FIA_FLAGS = {-1: "unknown", 0: "none", 1: "green", 2: "blue", 3: "yellow"}
ACTUAL_COMPOUND = {16: "C5", 17: "C4", 18: "C3", 19: "C2", 20: "C1", 21: "C0",
                   22: "C6", 7: "Inter", 8: "Wet"}
VISUAL_COMPOUND = {16: "Soft", 17: "Medium", 18: "Hard", 7: "Inter", 8: "Wet"}
TEAMS = {0: "Mercedes", 1: "Ferrari", 2: "Red Bull", 3: "Williams",
         4: "Aston Martin", 5: "Alpine", 6: "RB", 7: "Haas", 8: "McLaren",
         9: "Sauber"}
PLATFORMS = {1: "Steam", 3: "PlayStation", 4: "Xbox", 6: "Origin", 255: "?"}
EVENT_NAMES = {
    "SSTA": "Session started", "SEND": "Session ended", "FTLP": "Fastest lap",
    "RTMT": "Retirement", "DRSE": "DRS enabled", "DRSD": "DRS disabled",
    "TMPT": "Team mate in pits", "CHQF": "Chequered flag",
    "RCWN": "Race winner", "PENA": "Penalty", "SPTP": "Speed trap",
    "STLG": "Start lights", "LGOT": "Lights out",
    "DTSV": "Drive-through served", "SGSV": "Stop-go served",
    "FLBK": "Flashback", "BUTN": "Buttons", "RDFL": "Red flag",
    "OVTK": "Overtake", "SCAR": "Safety car", "COLL": "Collision",
}
