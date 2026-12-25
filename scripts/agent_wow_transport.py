"""Reusable, non-GM transport route registry & arrival-detection state machine (G-09).

Covers the three live-verified AzerothCore 3.3.5a transport routes:
  - 4170: Thunder Bluff elevator (Lowermesac.wmo, Map 1 <-> Map 1, docs/269)
  - 20808: Ratchet <-> Booty Bay ship (Map 1 <-> Map 0, docs/270-271)
  - 164871: Durotar <-> Tirisfal Glades zeppelin (Map 1 <-> Map 0, docs/272)

Design guarantees:
  - Zero GM commands or teleports anywhere in the runtime helper.
  - Zero `.gps` chat/log scraping for arrival confirmation: arrival is proved
    strictly from decoded worldstate (`SMSG_UPDATE_OBJECT` transport anchor,
    `transport_arrival` event / `transport_passenger` cross-map proof, live
    `MOVEMENTFLAG_ONTRANSPORT` + nonzero transport GUID, and live phase/berth
    geometry).
  - Never treats `NEW_WORLD` passenger-local coordinates or `ONTRANSPORT` with
    `transport_guid == '0'` (the `CHNG_TRANSPORT` disembark frame) as docked
    aboard state.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from agent_wow_worldstate import TYPEID_GAMEOBJECT

# Verified against AzerothCore UnitDefines.h:384 (MOVEMENTFLAG_ONTRANSPORT = 0x00000200).
MOVEMENTFLAG_ONTRANSPORT = 0x00000200

# Lifecycle phases matching docs/271 section 4.
PHASE_IDLE = "idle"
PHASE_STAGED = "staged"
PHASE_BOARD_READY = "board_ready"
PHASE_ABOARD = "aboard"
PHASE_TRANSFERRING = "transferring"
PHASE_CROSS_MAP_CONFIRMED = "cross_map_confirmed"
PHASE_ARRIVED_AT_DOCK = "arrived_at_dock"
PHASE_DISEMBARKED = "disembarked"

# Phases during which normal land pathing / combat pursuit / fallback_nav MUST be blocked.
LAND_BLOCKED_PHASES = frozenset({
    PHASE_ABOARD,
    PHASE_TRANSFERRING,
    PHASE_CROSS_MAP_CONFIRMED,
    PHASE_ARRIVED_AT_DOCK,
})


@dataclass(frozen=True)
class TransportLegSpec:
    """One verified directional leg of a transport route."""
    route_id: str
    direction: str
    from_map: int
    to_map: int
    board_stage_xyzo: tuple[float, float, float, float]
    exit_stage_xyzo: tuple[float, float, float, float]
    board_berth_xyzo: tuple[float, float, float, float]
    exit_berth_xyzo: tuple[float, float, float, float]
    board_dock_model: str
    exit_dock_model: str
    board_mode: str  # 'forward' | 'strafe_left' | 'strafe_right'
    exit_mode: str   # 'forward' | 'strafe_left' | 'strafe_right'
    board_phase_window_ms: tuple[int, int]
    exit_phase_window_ms: tuple[int, int]
    board_floor_z: float
    exit_floor_z: float


@dataclass(frozen=True)
class TransportRouteSpec:
    """Immutable specification of a verified AzerothCore 3.3.5a transport."""
    route_id: str
    kind: str  # 'elevator' | 'ship' | 'zeppelin'
    entry: int
    display_id: int
    period_ms: int
    cross_map: bool
    taxi_path_id: int | None
    deck_vmo: str | None
    deck_local_x_bounds: tuple[float, float] | None
    anchor_base_xyzo: tuple[float, float, float, float] | None  # Fixed base filter (e.g., 4170 vs 4171)
    legs: dict[str, TransportLegSpec]
    direction_aliases: dict[str, str]


@dataclass(frozen=True)
class TransportAnchor:
    """Live server-observed transport object anchor decoded from UPDATE_OBJECT."""
    guid: str
    entry: int
    display_id: int
    position_xyzo: tuple[float, float, float, float]
    progress_ms: int
    observed_monotonic_ms: int
    last_seq: int
    period_ms: int


TRANSPORT_ROUTES: dict[str, TransportRouteSpec] = {
    "thunder_bluff_lift_4170": TransportRouteSpec(
        route_id="thunder_bluff_lift_4170",
        kind="elevator",
        entry=4170,
        display_id=360,
        period_ms=30033,
        cross_map=False,
        taxi_path_id=None,
        deck_vmo=None,
        deck_local_x_bounds=None,
        anchor_base_xyzo=(-1286.24, 189.72, 130.08, -1.07338),
        legs={
            "down": TransportLegSpec(
                route_id="thunder_bluff_lift_4170",
                direction="down",
                from_map=1,
                to_map=1,
                board_stage_xyzo=(-1282.24, 182.791797, 129.993912, math.radians(120.0)),
                exit_stage_xyzo=(-1282.24, 182.791797, 68.55182, math.radians(30.0)),
                board_berth_xyzo=(-1286.24, 189.72, 130.08, -1.07338),
                exit_berth_xyzo=(-1286.24, 189.72, 130.08, -1.07338),
                board_dock_model="Lowermesac.wmo",
                exit_dock_model="Lowermesac.wmo",
                board_mode="forward",
                exit_mode="strafe_right",
                board_phase_window_ms=(1150, 2050),
                exit_phase_window_ms=(16100, 16800),
                board_floor_z=129.993912,
                exit_floor_z=68.55182,
            ),
            "up": TransportLegSpec(
                route_id="thunder_bluff_lift_4170",
                direction="up",
                from_map=1,
                to_map=1,
                board_stage_xyzo=(-1279.234, 193.6852, 68.55182, math.radians(210.0)),
                exit_stage_xyzo=(-1279.234, 193.6852, 129.993912, math.radians(300.0)),
                board_berth_xyzo=(-1286.24, 189.72, 130.08, -1.07338),
                exit_berth_xyzo=(-1286.24, 189.72, 130.08, -1.07338),
                board_dock_model="Lowermesac.wmo",
                exit_dock_model="Lowermesac.wmo",
                board_mode="forward",
                exit_mode="strafe_left",
                board_phase_window_ms=(16150, 17050),
                exit_phase_window_ms=(1100, 1800),
                board_floor_z=68.55182,
                exit_floor_z=129.993912,
            ),
        },
        direction_aliases={
            "outbound": "down",
            "return": "up",
            "upper_to_lower": "down",
            "lower_to_upper": "up",
        },
    ),
    "ratchet_booty_bay_ship_20808": TransportRouteSpec(
        route_id="ratchet_booty_bay_ship_20808",
        kind="ship",
        entry=20808,
        display_id=3015,
        period_ms=231110,
        cross_map=True,
        taxi_path_id=241,
        deck_vmo="Transportship.wmo.vmo",
        deck_local_x_bounds=(-4.02, -3.85),
        anchor_base_xyzo=None,
        legs={
            "ratchet_to_booty_bay": TransportLegSpec(
                route_id="ratchet_booty_bay_ship_20808",
                direction="ratchet_to_booty_bay",
                from_map=1,
                to_map=0,
                board_stage_xyzo=(-993.780195, -3828.825057, 5.618671, 4.194285),
                exit_stage_xyzo=(-14278.500, 568.20760, 6.431036, 4.389887),
                board_berth_xyzo=(-1005.6134, -3841.6477, 0.0, 2.6234884),
                exit_berth_xyzo=(-14277.7451, 582.86615, 0.0, 2.8190644),
                board_dock_model="Ratchet_Dock.wmo",
                exit_dock_model="Bootybay.wmo",
                board_mode="forward",
                exit_mode="forward",
                board_phase_window_ms=(42000, 73000),
                exit_phase_window_ms=(166000, 178000),
                board_floor_z=5.618671,
                exit_floor_z=6.431036,
            ),
            "booty_bay_to_ratchet": TransportLegSpec(
                route_id="ratchet_booty_bay_ship_20808",
                direction="booty_bay_to_ratchet",
                from_map=0,
                to_map=1,
                board_stage_xyzo=(-14278.455259, 568.342357, 6.396984, 1.248268),
                exit_stage_xyzo=(-993.79974, -3828.85900, 5.617979, 1.052663),
                board_berth_xyzo=(-14277.7451, 582.86615, 0.0, 2.8190644),
                exit_berth_xyzo=(-1005.6134, -3841.6477, 0.0, 2.6234884),
                board_dock_model="Bootybay.wmo",
                exit_dock_model="Ratchet_Dock.wmo",
                board_mode="forward",
                exit_mode="forward",
                board_phase_window_ms=(161000, 188000),
                exit_phase_window_ms=(50000, 62000),
                board_floor_z=6.396984,
                exit_floor_z=5.617979,
            ),
        },
        direction_aliases={
            "outbound": "ratchet_to_booty_bay",
            "return": "booty_bay_to_ratchet",
            "kalimdor_to_ek": "ratchet_to_booty_bay",
            "ek_to_kalimdor": "booty_bay_to_ratchet",
        },
    ),
    "durotar_tirisfal_zeppelin_164871": TransportRouteSpec(
        route_id="durotar_tirisfal_zeppelin_164871",
        kind="zeppelin",
        entry=164871,
        display_id=3031,
        period_ms=239262,
        cross_map=True,
        taxi_path_id=302,
        deck_vmo="Transport_Zeppelin.wmo.vmo",
        deck_local_x_bounds=(-5.19, -5.01),
        anchor_base_xyzo=None,
        legs={
            "durotar_to_tirisfal": TransportLegSpec(
                route_id="durotar_tirisfal_zeppelin_164871",
                direction="durotar_to_tirisfal",
                from_map=1,
                to_map=0,
                board_stage_xyzo=(1322.600977, -4652.496010, 53.828510, 4.807300),
                exit_stage_xyzo=(2065.962, 286.82156, 97.03141, 2.872310),
                board_berth_xyzo=(1318.1068, -4658.0469, 71.86043, 4.807300),
                exit_berth_xyzo=(2062.376, 292.99805, 114.97295, 2.872310),
                board_dock_model="Orczeppelinhouse_Durotar01.wmo",
                exit_dock_model="Lorderonzeppelin.wmo",
                board_mode="strafe_right",
                exit_mode="strafe_left",
                board_phase_window_ms=(50000, 65000),
                exit_phase_window_ms=(176000, 186000),
                board_floor_z=53.828510,
                exit_floor_z=97.03141,
            ),
            "tirisfal_to_durotar": TransportLegSpec(
                route_id="durotar_tirisfal_zeppelin_164871",
                direction="tirisfal_to_durotar",
                from_map=0,
                to_map=1,
                board_stage_xyzo=(2065.962006, 286.821436, 97.031410, 2.872310),
                exit_stage_xyzo=(1322.601, -4652.494, 53.82851, 4.807300),
                board_berth_xyzo=(2062.376, 292.99805, 114.97295, 2.872310),
                exit_berth_xyzo=(1318.1068, -4658.0469, 71.86043, 4.807300),
                board_dock_model="Lorderonzeppelin.wmo",
                exit_dock_model="Orczeppelinhouse_Durotar01.wmo",
                board_mode="strafe_right",
                exit_mode="strafe_left",
                board_phase_window_ms=(170000, 190000),
                exit_phase_window_ms=(54000, 61000),
                board_floor_z=97.031410,
                exit_floor_z=53.82851,
            ),
        },
        direction_aliases={
            "outbound": "durotar_to_tirisfal",
            "return": "tirisfal_to_durotar",
            "orgrimmar_to_undercity": "durotar_to_tirisfal",
            "undercity_to_orgrimmar": "tirisfal_to_durotar",
        },
    ),
}

TRANSPORT_BY_ENTRY: dict[int, TransportRouteSpec] = {
    spec.entry: spec for spec in TRANSPORT_ROUTES.values()
}


def get_transport_route(route_or_entry: str | int) -> TransportRouteSpec:
    """Lookup a verified transport route by canonical route_id or GameObject entry."""
    if isinstance(route_or_entry, int):
        if route_or_entry in TRANSPORT_BY_ENTRY:
            return TRANSPORT_BY_ENTRY[route_or_entry]
        raise KeyError(f"unknown transport entry: {route_or_entry}")
    key = str(route_or_entry).strip()
    if key in TRANSPORT_ROUTES:
        return TRANSPORT_ROUTES[key]
    if key.isdigit() and int(key) in TRANSPORT_BY_ENTRY:
        return TRANSPORT_BY_ENTRY[int(key)]
    raise KeyError(f"unknown transport route: {route_or_entry!r}")


def get_transport_leg(route_or_entry: str | int, direction: str) -> tuple[TransportRouteSpec, TransportLegSpec]:
    """Lookup a verified (route, leg) pair by route_id/entry and direction or alias."""
    route = get_transport_route(route_or_entry)
    key = str(direction).strip().lower()
    canonical = route.direction_aliases.get(key, key)
    if canonical not in route.legs:
        raise KeyError(f"unknown direction {direction!r} for route {route.route_id}")
    return route, route.legs[canonical]


def find_transport_leg(
    from_map: int,
    to_map: int,
    *,
    near_xyz: tuple[float, float, float] | list[float] | None = None,
    max_stage_dist: float | None = None,
) -> tuple[TransportRouteSpec, TransportLegSpec] | None:
    """Find the closest verified transport leg connecting from_map -> to_map."""
    candidates: list[tuple[float, TransportRouteSpec, TransportLegSpec]] = []
    for route in TRANSPORT_ROUTES.values():
        for leg in route.legs.values():
            if leg.from_map != int(from_map) or leg.to_map != int(to_map):
                continue
            if near_xyz is not None:
                dist = math.dist(near_xyz[:3], leg.board_stage_xyzo[:3])
                if max_stage_dist is not None and dist > float(max_stage_dist):
                    continue
            else:
                dist = 0.0
            candidates.append((dist, route, leg))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1].route_id, item[2].direction))
    _, route, leg = candidates[0]
    return route, leg


def angular_diff_rad(a: float, b: float) -> float:
    """Circular shortest angular distance in [0, pi] (docs/272 wrap-around safe)."""
    diff = (float(a) - float(b) + math.pi) % math.tau - math.pi
    return abs(diff)


def compute_transport_phase_ms(
    anchor_progress_ms: int,
    anchor_monotonic_ms: int,
    now_monotonic_ms: int,
    period_ms: int,
) -> int:
    """Compute live transport cycle phase using the session's monotonic clock."""
    if period_ms <= 0:
        raise ValueError("period_ms must be positive")
    elapsed = max(0, int(now_monotonic_ms) - int(anchor_monotonic_ms))
    return (int(anchor_progress_ms) + elapsed) % int(period_ms)


def is_phase_in_window(phase_ms: int, window_ms: tuple[int, int], period_ms: int) -> bool:
    """Return True iff phase_ms falls within [start, end] modulo period_ms."""
    if period_ms <= 0:
        raise ValueError("period_ms must be positive")
    p = int(phase_ms) % int(period_ms)
    lo = int(window_ms[0]) % int(period_ms)
    hi = int(window_ms[1]) % int(period_ms)
    if lo <= hi:
        return lo <= p <= hi
    return p >= lo or p <= hi


def reconstruct_transport_base(
    world_xyzo: tuple[float, float, float, float] | list[float],
    local_xyzo: tuple[float, float, float, float] | list[float],
    *,
    fixed_z: float | None = None,
) -> tuple[float, float, float, float]:
    """Invert passenger local_xyzo and world_xyzo into transport base XYZO."""
    wx, wy, wz, wo = (float(world_xyzo[i]) for i in range(4))
    lx, ly, lz, lo = (float(local_xyzo[i]) for i in range(4))
    yaw = (wo - lo) % math.tau
    cs, sn = math.cos(yaw), math.sin(yaw)
    bx = wx - lx * cs + ly * sn
    by = wy - lx * sn - ly * cs
    bz = float(fixed_z) if fixed_z is not None else (wz - lz)
    return (bx, by, bz, yaw)


def berth_matches(
    base_xyzo: tuple[float, float, float, float] | list[float],
    target_berth_xyzo: tuple[float, float, float, float] | list[float],
    *,
    max_xyz_dist: float = 0.05,
    max_yaw_diff: float = 0.01,
) -> bool:
    """Check whether observed transport base XYZO matches a verified dock berth."""
    xyz_dist = math.dist(
        (float(base_xyzo[0]), float(base_xyzo[1]), float(base_xyzo[2])),
        (float(target_berth_xyzo[0]), float(target_berth_xyzo[1]), float(target_berth_xyzo[2])),
    )
    yaw_diff = angular_diff_rad(float(base_xyzo[3]), float(target_berth_xyzo[3]))
    return xyz_dist <= float(max_xyz_dist) and yaw_diff <= float(max_yaw_diff)


def find_live_transport_anchor(
    world_state: dict[str, Any] | None,
    route: TransportRouteSpec,
    *,
    observed_monotonic_ms: int = 0,
    max_anchor_base_dist: float = 0.05,
) -> TransportAnchor | None:
    """Find a live verified transport GameObject anchor from decoded worldstate."""
    if not isinstance(world_state, dict):
        return None
    for obj in world_state.get("visible_objects") or ():
        if not isinstance(obj, dict) or obj.get("type_id") != TYPEID_GAMEOBJECT:
            continue
        if obj.get("entry") != route.entry:
            continue
        if obj.get("display_id") != route.display_id:
            continue
        fields = obj.get("fields") or {}
        if route.cross_map and "16" in fields and int(fields["16"]) != route.period_ms:
            continue
        mv = obj.get("movement") or {}
        pos = mv.get("position_xyzo")
        progress = mv.get("transport_progress_ms")
        guid = str(obj.get("guid") or "")
        if not guid or guid == "0" or not isinstance(pos, (list, tuple)) or len(pos) < 4:
            continue
        if not isinstance(progress, int) or not (0 <= progress < route.period_ms):
            continue
        pos_tuple = (float(pos[0]), float(pos[1]), float(pos[2]), float(pos[3]))
        if route.anchor_base_xyzo is not None:
            if not berth_matches(pos_tuple, route.anchor_base_xyzo, max_xyz_dist=max_anchor_base_dist, max_yaw_diff=0.01):
                continue
        return TransportAnchor(
            guid=guid,
            entry=route.entry,
            display_id=route.display_id,
            position_xyzo=pos_tuple,
            progress_ms=progress,
            observed_monotonic_ms=int(observed_monotonic_ms),
            last_seq=int(obj.get("last_seq") or 0),
            period_ms=route.period_ms,
        )
    return None


def _self_transport_binding(world_state: dict[str, Any]) -> tuple[bool, str | None, tuple[float, float, float, float] | None]:
    """Return (is_bound_aboard, transport_guid, local_xyzo) from decoded worldstate.

    Enforces docs/269-272 invariant: MOVEMENTFLAG_ONTRANSPORT with guid == '0'
    is the CHNG_TRANSPORT disembark frame, NOT an active aboard binding.
    """
    me = world_state.get("self")
    if not isinstance(me, dict):
        return False, None, None
    mv = me.get("movement") or {}
    flags = int(mv.get("movement_flags") or 0)
    ride = mv.get("transport") or {}
    guid = str(ride.get("guid") or "")
    local = ride.get("local_xyzo")
    local_t = (
        (float(local[0]), float(local[1]), float(local[2]), float(local[3]))
        if isinstance(local, (list, tuple)) and len(local) >= 4
        else None
    )
    if (flags & MOVEMENTFLAG_ONTRANSPORT) and guid and guid != "0":
        return True, guid, local_t
    return False, (guid if guid and guid != "0" else None), local_t


class TransportRideTracker:
    """Reusable, non-GM state machine tracking boarding, transit, and arrival.

    Drives arrival confirmation purely from decoded worldstate (`visible_objects`,
    `event_log` `transport_arrival`, `transport_passenger`, `current_map`,
    `transfer_pending`, and live anchor phase/berth geometry) with zero `.gps`
    and zero GM teleports.
    """

    def __init__(
        self,
        route_or_entry: str | int,
        direction: str,
        *,
        stage_pos_tol: float = 0.35,
        stage_yaw_tol: float = 0.15,
        berth_xyz_tol: float = 0.05,
        berth_yaw_tol: float = 0.01,
        max_anchor_age_ms: int = 80000,
    ) -> None:
        self.route, self.leg = get_transport_leg(route_or_entry, direction)
        self.stage_pos_tol = float(stage_pos_tol)
        self.stage_yaw_tol = float(stage_yaw_tol)
        self.berth_xyz_tol = float(berth_xyz_tol)
        self.berth_yaw_tol = float(berth_yaw_tol)
        self.max_anchor_age_ms = int(max_anchor_age_ms)

        self.phase: str = PHASE_IDLE
        self.anchor: TransportAnchor | None = None
        self.transport_guid: str | None = None
        self.cross_map_confirmed: bool = False
        self.arrival_event: dict[str, Any] | None = None
        self.disembark_position_xyzo: tuple[float, float, float, float] | None = None
        self.last_phase_ms: int | None = None
        self._last_seen_event_seq: int = 0

    def should_block_land_navigation(self) -> bool:
        """True while aboard/transferring/docking so static ground pathing stays locked."""
        return self.phase in LAND_BLOCKED_PHASES

    def board_plan(self) -> dict[str, Any]:
        """Return exact verified boarding parameters for upper-layer motion runners."""
        return {
            "route_id": self.route.route_id,
            "direction": self.leg.direction,
            "kind": self.route.kind,
            "entry": self.route.entry,
            "from_map": self.leg.from_map,
            "board_stage_xyzo": list(self.leg.board_stage_xyzo),
            "board_dock_model": self.leg.board_dock_model,
            "board_mode": self.leg.board_mode,
            "board_phase_window_ms": list(self.leg.board_phase_window_ms),
            "board_floor_z": self.leg.board_floor_z,
            "transport_guid": self.transport_guid or (self.anchor.guid if self.anchor else None),
        }

    def disembark_plan(self) -> dict[str, Any]:
        """Return exact verified disembark parameters for upper-layer motion runners."""
        return {
            "route_id": self.route.route_id,
            "direction": self.leg.direction,
            "kind": self.route.kind,
            "entry": self.route.entry,
            "to_map": self.leg.to_map,
            "exit_stage_xyzo": list(self.leg.exit_stage_xyzo),
            "exit_dock_model": self.leg.exit_dock_model,
            "exit_mode": self.leg.exit_mode,
            "exit_phase_window_ms": list(self.leg.exit_phase_window_ms),
            "exit_floor_z": self.leg.exit_floor_z,
            "transport_guid": self.transport_guid,
            "ready_to_disembark": self.phase == PHASE_ARRIVED_AT_DOCK,
        }

    def _refresh_anchor(self, world_state: dict[str, Any], now_monotonic_ms: int) -> None:
        fresh = find_live_transport_anchor(
            world_state,
            self.route,
            observed_monotonic_ms=now_monotonic_ms,
            max_anchor_base_dist=max(self.berth_xyz_tol, 0.05),
        )
        if fresh is not None:
            if self.anchor is None or fresh.guid != self.anchor.guid or fresh.last_seq > self.anchor.last_seq:
                self.anchor = fresh

    def _anchor_phase_ms(self, now_monotonic_ms: int) -> int | None:
        if self.anchor is None:
            return None
        age = int(now_monotonic_ms) - self.anchor.observed_monotonic_ms
        if age < 0 or age > self.max_anchor_age_ms:
            return None
        return compute_transport_phase_ms(
            self.anchor.progress_ms,
            self.anchor.observed_monotonic_ms,
            now_monotonic_ms,
            self.route.period_ms,
        )

    def _check_cross_map_arrival_event(self, world_state: dict[str, Any], bound_guid: str | None) -> bool:
        """Verify decoded worldstate transport_arrival event (zero .gps dependency)."""
        if not self.route.cross_map:
            return True
        if world_state.get("transfer_pending"):
            return False
        if world_state.get("current_map") != self.leg.to_map:
            return False
        passenger = world_state.get("transport_passenger")
        if not isinstance(passenger, dict):
            return False
        if passenger.get("transport_entry") != self.route.entry:
            return False
        if passenger.get("map") != self.leg.to_map:
            return False
        if passenger.get("orig_map") is not None and passenger.get("orig_map") != self.leg.from_map:
            return False

        for ev in world_state.get("event_log") or ():
            if not isinstance(ev, dict) or ev.get("kind") != "transport_arrival":
                continue
            seq = int(ev.get("sequence") or 0)
            ev_guid = str(ev.get("transport_guid") or "")
            if ev.get("map") != self.leg.to_map or not ev_guid or ev_guid == "0":
                continue
            if self.transport_guid is not None and ev_guid != self.transport_guid:
                continue
            if bound_guid is not None and ev_guid != bound_guid:
                continue
            if seq >= self._last_seen_event_seq:
                self._last_seen_event_seq = seq
                self.arrival_event = dict(ev)
                self.transport_guid = ev_guid
                return True
        return self.arrival_event is not None and bound_guid == self.transport_guid

    def update(self, world_state: dict[str, Any], *, now_monotonic_ms: int) -> dict[str, Any]:
        """Advance the ride state machine from a fresh decoded worldstate snapshot."""
        if not isinstance(world_state, dict):
            raise ValueError("world_state dict required")
        now_ms = int(now_monotonic_ms)
        self._refresh_anchor(world_state, now_ms)
        phase_ms = self._anchor_phase_ms(now_ms)
        self.last_phase_ms = phase_ms

        cur_map = world_state.get("current_map")
        transfer_pending = bool(world_state.get("transfer_pending", False))
        me = world_state.get("self") or {}
        mv = me.get("movement") or {}
        pos = mv.get("position_xyzo")
        pos_tuple = (
            (float(pos[0]), float(pos[1]), float(pos[2]), float(pos[3]))
            if isinstance(pos, (list, tuple)) and len(pos) >= 4
            else None
        )
        aboard, bound_guid, local_xyzo = _self_transport_binding(world_state)

        # Transition: disembarked cleanly on destination map after having been aboard/arrived.
        if (
            self.phase in (PHASE_ARRIVED_AT_DOCK, PHASE_ABOARD, PHASE_CROSS_MAP_CONFIRMED)
            and not aboard
            and not transfer_pending
            and cur_map == self.leg.to_map
            and (not self.route.cross_map or self.cross_map_confirmed)
            and pos_tuple is not None
        ):
            self.phase = PHASE_DISEMBARKED
            self.disembark_position_xyzo = pos_tuple
            return self.status()

        # Transition: cross-map transfer in progress.
        if self.route.cross_map and transfer_pending and self.phase in (PHASE_ABOARD, PHASE_TRANSFERRING, PHASE_BOARD_READY):
            self.phase = PHASE_TRANSFERRING
            return self.status()

        # Transition: character is genuinely bound to a nonzero transport GUID.
        if aboard and bound_guid is not None:
            if self.anchor is None or self.anchor.guid == bound_guid or self.transport_guid == bound_guid:
                self.transport_guid = bound_guid
                if self.route.cross_map:
                    if self._check_cross_map_arrival_event(world_state, bound_guid):
                        self.cross_map_confirmed = True
                        in_exit = (
                            phase_ms is not None
                            and is_phase_in_window(phase_ms, self.leg.exit_phase_window_ms, self.route.period_ms)
                        )
                        berth_ok = True
                        if pos_tuple is not None and local_xyzo is not None:
                            fixed_z = 0.0 if self.route.kind == "ship" else None
                            recon = reconstruct_transport_base(pos_tuple, local_xyzo, fixed_z=fixed_z)
                            berth_ok = berth_matches(
                                recon,
                                self.leg.exit_berth_xyzo,
                                max_xyz_dist=self.berth_xyz_tol,
                                max_yaw_diff=self.berth_yaw_tol,
                            )
                        elif self.anchor is not None:
                            berth_ok = berth_matches(
                                self.anchor.position_xyzo,
                                self.leg.exit_berth_xyzo,
                                max_xyz_dist=self.berth_xyz_tol,
                                max_yaw_diff=self.berth_yaw_tol,
                            )
                        if in_exit and berth_ok:
                            self.phase = PHASE_ARRIVED_AT_DOCK
                        else:
                            self.phase = PHASE_CROSS_MAP_CONFIRMED
                    elif cur_map == self.leg.from_map:
                        self.phase = PHASE_ABOARD
                    else:
                        # Crossed map without verified transport_arrival yet (mid-ocean/air): never dock!
                        self.phase = PHASE_TRANSFERRING
                else:
                    # Same-map elevator (4170): check exit phase window directly from live anchor.
                    in_exit = (
                        phase_ms is not None
                        and is_phase_in_window(phase_ms, self.leg.exit_phase_window_ms, self.route.period_ms)
                    )
                    self.phase = PHASE_ARRIVED_AT_DOCK if in_exit else PHASE_ABOARD
                return self.status()

        # Not aboard and not yet disembarked: evaluate pre-boarding staging & board readiness.
        if self.phase in (PHASE_IDLE, PHASE_STAGED, PHASE_BOARD_READY):
            in_combat = bool(me.get("in_combat", False))
            staged_ok = (
                cur_map == self.leg.from_map
                and not transfer_pending
                and not in_combat
                and pos_tuple is not None
                and math.dist(pos_tuple[:3], self.leg.board_stage_xyzo[:3]) <= self.stage_pos_tol
                and angular_diff_rad(pos_tuple[3], self.leg.board_stage_xyzo[3]) <= self.stage_yaw_tol
            )
            if not staged_ok:
                self.phase = PHASE_IDLE
                return self.status()
            self.phase = PHASE_STAGED
            if self.anchor is not None and phase_ms is not None:
                in_board = is_phase_in_window(phase_ms, self.leg.board_phase_window_ms, self.route.period_ms)
                berth_ok = berth_matches(
                    self.anchor.position_xyzo,
                    self.leg.board_berth_xyzo,
                    max_xyz_dist=self.berth_xyz_tol,
                    max_yaw_diff=self.berth_yaw_tol,
                )
                if in_board and berth_ok:
                    self.transport_guid = self.anchor.guid
                    self.phase = PHASE_BOARD_READY
        return self.status()

    def status(self) -> dict[str, Any]:
        return {
            "route_id": self.route.route_id,
            "direction": self.leg.direction,
            "kind": self.route.kind,
            "entry": self.route.entry,
            "phase": self.phase,
            "transport_guid": self.transport_guid,
            "cross_map_confirmed": self.cross_map_confirmed,
            "phase_ms": self.last_phase_ms,
            "block_land_navigation": self.should_block_land_navigation(),
            "ready_to_board": self.phase == PHASE_BOARD_READY,
            "ready_to_disembark": self.phase == PHASE_ARRIVED_AT_DOCK,
            "disembarked": self.phase == PHASE_DISEMBARKED,
            "disembark_position_xyzo": (
                list(self.disembark_position_xyzo) if self.disembark_position_xyzo is not None else None
            ),
        }
