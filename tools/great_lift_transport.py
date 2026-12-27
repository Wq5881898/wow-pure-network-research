"""The Great Lift (Thousand Needles / Southern Barrens) transport preset & driver.

Strictly offline-safe module that extends ``scripts/agent_wow_transport.py`` (G-09)
WITHOUT modifying any file under ``scripts/*.py`` (preserving frozen code-hash
monitoring of active ``scripts/leveling_chain.py`` sessions).

All GameObject entries, DB GUIDs, spawn bases, animation nodes, deck geometry,
and station floor heights were measured directly against local ``acore_world``,
``TransportAnimation.dbc``, ``TransportRotation.dbc``, ``GameObjectDisplayInfo.dbc``,
``Elevatorcar.m2.vmo``, and ``Thousandneedleselevator.wmo`` (VMAP_4.8):

Selected optimal car for descent (Barrens -> Thousand Needles):
  - Entry 11899 (DB GUID 16876, "Mesa Elevator", displayId 360, Elevatorcar.m2.vmo)
  - Spawn base XYZO: (-4670.77, -1849.61, -44.1442, -0.18326)
  - Period: 30000 ms, 13 DBC animation nodes, 0 rotation nodes
    * Lower stop [0, 5000] ms:     dz = 0.0         (car Z = -44.14420, deck Z = -44.10422, WMO floor = -44.17822)
    * Upper stop [15000, 20000] ms: dz = +129.55368  (car Z = +85.40948, deck Z = +85.44946, WMO floor = +85.31942)
  - Upper board doorway: world az=340 deg (car local 350.5 deg -> Door A [324..9 deg], clear of all 6 pillars)
  - Lower exit doorway:  world az=217 deg (car local 227.5 deg -> Door E [207..253 deg], clear of all 6 pillars)
  - Why 11899 (South) over 11898 (North, GUID 16874):
    * 11899 exits SW directly down the wooden ramp (29.4 deg, 0 fallback_nav, 44 yd to canyon road)
      with a nearly flush -0.074 yd step off the deck onto Thousandneedleselevator.wmo.
    * 11898 exits NW into a -56.5 yd pit requiring an 88.7 yd climb over a 56.2 deg slope
      (exceeds 50 deg client climb limit), had 4/6 fallback_nav hits, and has a -0.324 yd drop.
  - Disambiguation: Freewind Post also spawns entries 11898 (GUID 16875) and 11899 (GUID 16877),
    so ``anchor_base_xyzo`` matching is mandatory.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from agent_wow_transport import (
    LAND_BLOCKED_PHASES,
    MOVEMENTFLAG_ONTRANSPORT,
    PHASE_ABOARD,
    PHASE_ARRIVED_AT_DOCK,
    PHASE_BOARD_READY,
    PHASE_CROSS_MAP_CONFIRMED,
    PHASE_DISEMBARKED,
    PHASE_IDLE,
    PHASE_STAGED,
    PHASE_TRANSFERRING,
    TransportAnchor,
    TransportLegSpec,
    TransportRideTracker,
    TransportRouteSpec,
    angular_diff_rad,
    berth_matches,
    compute_transport_phase_ms,
    find_live_transport_anchor,
    is_phase_in_window,
    reconstruct_transport_base,
)

# Verified against local Elevatorcar.m2.vmo (4 floor triangles all at local_z = 0.039980)
# and docs/269 live Thunder Bluff 4170 (displayId 360) capture (local_z = 0.03998).
ELEVATOR_CAR_DECK_LOCAL_Z = 0.039980
ELEVATOR_CAR_DECK_RADIUS_YD = 4.4
ELEVATOR_STATION_WMO = "Thousandneedleselevator.wmo"
ELEVATOR_DISPLAY_ID = 360

# Wire opcodes verified in tools/asq_root/lift.go & docs/269 (zero forged landing packets):
OPCODE_MOVE_START_FORWARD = 0xB5
OPCODE_MOVE_STOP = 0xB7
OPCODE_MOVE_SET_FACING = 0xDA
OPCODE_MOVE_HEARTBEAT = 0xEE
OPCODE_MOVE_CHANGE_TRANSPORT = 0x38D
MOVEMENTFLAG_FORWARD = 0x00000001

# Exact 13 TransportAnimation.dbc nodes for entry 11899 (period 30000 ms, lateral |dx|,|dy| <= 5e-6).
GREAT_LIFT_11899_ANIMATION_NODES: tuple[tuple[int, float], ...] = (
    (0, 0.0),
    (5000, 0.0),
    (5900, 1.201138),
    (6667, 4.690253),
    (13100, 121.523071),
    (14067, 127.640358),
    (15000, 129.55368),
    (20000, 129.55368),
    (21000, 127.604843),
    (21800, 122.328789),
    (27933, 8.591193),
    (28967, 1.968553),
    (30000, 0.0),
)

# Exact 14 TransportAnimation.dbc nodes for entry 11898 (secondary North car, documented reference).
GREAT_LIFT_11898_ANIMATION_NODES: tuple[tuple[int, float], ...] = (
    (0, 0.0),
    (5000, 0.0),
    (6100, -1.754788),
    (6867, -5.176656),
    (12867, -124.866852),
    (13833, -127.901558),
    (15000, -129.299881),
    (20000, -129.299881),
    (21333, -127.888763),
    (22233, -124.790787),
    (28133, -5.247491),
    (28800, -1.585036),
    (29900, -0.108609),
    (30000, 0.0),
)

# Optimal car: South elevator (entry 11899, DB GUID 16876)
GREAT_LIFT_11899_DB_GUID = 16876
GREAT_LIFT_11899_BASE_XYZO = (-4670.77, -1849.61, -44.1442, -0.18326)
GREAT_LIFT_11899_UPPER_STOP_DZ = 129.55368
GREAT_LIFT_11899_UPPER_CAR_Z = round(GREAT_LIFT_11899_BASE_XYZO[2] + GREAT_LIFT_11899_UPPER_STOP_DZ, 5)  # 85.40948
GREAT_LIFT_11899_LOWER_CAR_Z = GREAT_LIFT_11899_BASE_XYZO[2]  # -44.1442

GREAT_LIFT_11899_UPPER_FLOOR_Z = 85.31942
GREAT_LIFT_11899_LOWER_FLOOR_Z = -44.17822

GREAT_LIFT_11899_UPPER_AZ_DEG = 340.0  # Door A center (car local 350.5 deg)
GREAT_LIFT_11899_LOWER_AZ_DEG = 217.0  # Door E center (car local 227.5 deg)
GREAT_LIFT_11899_STAGE_RADIUS_YD = 8.0

GREAT_LIFT_11899_UPPER_STAGE_XYZ = (
    round(GREAT_LIFT_11899_BASE_XYZO[0] + GREAT_LIFT_11899_STAGE_RADIUS_YD * math.cos(math.radians(GREAT_LIFT_11899_UPPER_AZ_DEG)), 5),
    round(GREAT_LIFT_11899_BASE_XYZO[1] + GREAT_LIFT_11899_STAGE_RADIUS_YD * math.sin(math.radians(GREAT_LIFT_11899_UPPER_AZ_DEG)), 5),
    GREAT_LIFT_11899_UPPER_FLOOR_Z,
)  # (-4663.25246, -1852.34616, 85.31942)

GREAT_LIFT_11899_LOWER_EXIT_XYZ = (
    round(GREAT_LIFT_11899_BASE_XYZO[0] + GREAT_LIFT_11899_STAGE_RADIUS_YD * math.cos(math.radians(GREAT_LIFT_11899_LOWER_AZ_DEG)), 5),
    round(GREAT_LIFT_11899_BASE_XYZO[1] + GREAT_LIFT_11899_STAGE_RADIUS_YD * math.sin(math.radians(GREAT_LIFT_11899_LOWER_AZ_DEG)), 5),
    GREAT_LIFT_11899_LOWER_FLOOR_Z,
)  # (-4677.15908, -1854.42452, -44.17822)

# Facing headings (radians in [0, 2*pi))
GREAT_LIFT_11899_BOARD_DOWN_YAW = round(math.radians((GREAT_LIFT_11899_UPPER_AZ_DEG + 180.0) % 360.0), 6)  # 160 deg -> 2.792527
GREAT_LIFT_11899_EXIT_DOWN_YAW = round(math.radians(GREAT_LIFT_11899_LOWER_AZ_DEG), 6)                      # 217 deg -> 3.787364
GREAT_LIFT_11899_BOARD_UP_YAW = round(math.radians((GREAT_LIFT_11899_LOWER_AZ_DEG + 180.0) % 360.0), 6)     #  37 deg -> 0.645772
GREAT_LIFT_11899_EXIT_UP_YAW = round(math.radians(GREAT_LIFT_11899_UPPER_AZ_DEG), 6)                        # 340 deg -> 5.934119

# Freewind Post same-entry non-matching bases (for explicit disambiguation verification)
FREEWIND_POST_11899_BASE_XYZO = (-5382.5, -2489.42, -40.5284, 2.36492)
GREAT_LIFT_11898_BASE_XYZO = (-4665.43, -1827.67, 85.4053, 0.061086)

GREAT_LIFT_CAR_11899_ROUTE = TransportRouteSpec(
    route_id="thousand_needles_great_lift_11899",
    kind="elevator",
    entry=11899,
    display_id=ELEVATOR_DISPLAY_ID,
    period_ms=30000,
    cross_map=False,
    taxi_path_id=None,
    deck_vmo="Elevatorcar.m2.vmo",
    deck_local_x_bounds=(-ELEVATOR_CAR_DECK_RADIUS_YD, ELEVATOR_CAR_DECK_RADIUS_YD),
    anchor_base_xyzo=GREAT_LIFT_11899_BASE_XYZO,
    legs={
        "down": TransportLegSpec(
            route_id="thousand_needles_great_lift_11899",
            direction="down",
            from_map=1,
            to_map=1,
            board_stage_xyzo=(*GREAT_LIFT_11899_UPPER_STAGE_XYZ, GREAT_LIFT_11899_BOARD_DOWN_YAW),
            exit_stage_xyzo=(*GREAT_LIFT_11899_LOWER_EXIT_XYZ, GREAT_LIFT_11899_EXIT_DOWN_YAW),
            board_berth_xyzo=GREAT_LIFT_11899_BASE_XYZO,
            exit_berth_xyzo=GREAT_LIFT_11899_BASE_XYZO,
            board_dock_model=ELEVATOR_STATION_WMO,
            exit_dock_model=ELEVATOR_STATION_WMO,
            board_mode="forward",
            exit_mode="forward",
            # Upper stop is stationary [15000, 20000] ms; boarding takes ~1143 ms at 7 yd/s.
            # Entering in [16000, 17200] ms leaves >= 2800 ms margin before descent starts at 20000 ms.
            board_phase_window_ms=(16000, 17200),
            # Lower stop is stationary [0, 5000] ms; disembarking takes ~1143 ms at 7 yd/s.
            # Exiting in [1000, 2200] ms leaves >= 2800 ms margin before ascent starts at 5000 ms.
            exit_phase_window_ms=(1000, 2200),
            board_floor_z=GREAT_LIFT_11899_UPPER_FLOOR_Z,
            exit_floor_z=GREAT_LIFT_11899_LOWER_FLOOR_Z,
        ),
        "up": TransportLegSpec(
            route_id="thousand_needles_great_lift_11899",
            direction="up",
            from_map=1,
            to_map=1,
            board_stage_xyzo=(*GREAT_LIFT_11899_LOWER_EXIT_XYZ, GREAT_LIFT_11899_BOARD_UP_YAW),
            exit_stage_xyzo=(*GREAT_LIFT_11899_UPPER_STAGE_XYZ, GREAT_LIFT_11899_EXIT_UP_YAW),
            board_berth_xyzo=GREAT_LIFT_11899_BASE_XYZO,
            exit_berth_xyzo=GREAT_LIFT_11899_BASE_XYZO,
            board_dock_model=ELEVATOR_STATION_WMO,
            exit_dock_model=ELEVATOR_STATION_WMO,
            board_mode="forward",
            exit_mode="forward",
            board_phase_window_ms=(1000, 2200),
            exit_phase_window_ms=(16000, 17200),
            board_floor_z=GREAT_LIFT_11899_LOWER_FLOOR_Z,
            exit_floor_z=GREAT_LIFT_11899_UPPER_FLOOR_Z,
        ),
    },
    direction_aliases={
        "outbound": "down",
        "return": "up",
        "upper_to_lower": "down",
        "lower_to_upper": "up",
        "barrens_to_thousand_needles": "down",
        "thousand_needles_to_barrens": "up",
    },
)

GREAT_LIFT_ROUTES: dict[str, TransportRouteSpec] = {
    GREAT_LIFT_CAR_11899_ROUTE.route_id: GREAT_LIFT_CAR_11899_ROUTE,
}


def interpolate_animation_dz(
    phase_ms: int,
    nodes: tuple[tuple[int, float], ...] = GREAT_LIFT_11899_ANIMATION_NODES,
) -> float:
    """Linearly interpolate vertical displacement dz(phase_ms) from TransportAnimation.dbc."""
    period = nodes[-1][0]
    p = int(phase_ms) % int(period)
    for (t0, z0), (t1, z1) in zip(nodes, nodes[1:]):
        if t0 <= p < t1:
            if t1 == t0:
                return float(z0)
            return float(z0 + (z1 - z0) * (p - t0) / (t1 - t0))
    return float(nodes[-1][1])


def great_lift_11899_car_z(phase_ms: int) -> float:
    """Return world Z of the Great Lift 11899 car origin at cycle phase ``phase_ms``."""
    return GREAT_LIFT_11899_BASE_XYZO[2] + interpolate_animation_dz(phase_ms, GREAT_LIFT_11899_ANIMATION_NODES)


def great_lift_11899_deck_z(phase_ms: int) -> float:
    """Return world Z of the Elevatorcar.m2.vmo walkable deck at ``phase_ms``."""
    return great_lift_11899_car_z(phase_ms) + ELEVATOR_CAR_DECK_LOCAL_Z


def is_great_lift_stationary_at(phase_ms: int, stop: str) -> bool:
    """Return True iff Great Lift 11899 is stationary at 'upper' or 'lower' stop."""
    p = int(phase_ms) % GREAT_LIFT_CAR_11899_ROUTE.period_ms
    key = str(stop).strip().lower()
    if key == "lower":
        return 0 <= p <= 5000
    if key == "upper":
        return 15000 <= p <= 20000
    raise ValueError(f"unknown stop {stop!r}; expected 'upper' or 'lower'")


def world_to_transport_local(
    world_xyzo: tuple[float, float, float, float] | list[float],
    transport_base_xyzo: tuple[float, float, float, float] | list[float],
) -> tuple[float, float, float, float]:
    """Convert world XYZO to AzerothCore passenger local XYZO (matches tools/asq_root/lift.go)."""
    wx, wy, wz, wo = (float(world_xyzo[i]) for i in range(4))
    bx, by, bz, byaw = (float(transport_base_xyzo[i]) for i in range(4))
    dx, dy = wx - bx, wy - by
    cs, sn = math.cos(byaw), math.sin(byaw)
    lx = dx * cs + dy * sn
    ly = dy * cs - dx * sn
    lz = wz - bz
    lo = (wo - byaw) % math.tau
    return (lx, ly, lz, lo)


def transport_local_to_world(
    local_xyzo: tuple[float, float, float, float] | list[float],
    transport_base_xyzo: tuple[float, float, float, float] | list[float],
) -> tuple[float, float, float, float]:
    """Convert AzerothCore passenger local XYZO back to world XYZO."""
    lx, ly, lz, lo = (float(local_xyzo[i]) for i in range(4))
    bx, by, bz, byaw = (float(transport_base_xyzo[i]) for i in range(4))
    cs, sn = math.cos(byaw), math.sin(byaw)
    wx = bx + lx * cs - ly * sn
    wy = by + lx * sn + ly * cs
    wz = bz + lz
    wo = (byaw + lo) % math.tau
    return (wx, wy, wz, wo)


@dataclass(frozen=True)
class LiftMotionFrame:
    """One verified client movement frame during elevator boarding or disembarkation."""

    offset_ms: int
    opcode: int
    movement_flags: int
    world_xyzo: tuple[float, float, float, float]
    transport_guid: str | None  # None: no ONTRANSPORT; '0': detach CHNG_TRANSPORT; nonzero: aboard
    local_xyzo: tuple[float, float, float, float] | None
    phase_ms: int
    support_surface: str  # 'Thousandneedleselevator.wmo' | 'Elevatorcar.m2.vmo'


def get_great_lift_leg(direction: str = "down") -> tuple[TransportRouteSpec, TransportLegSpec]:
    """Resolve (route, leg) for Great Lift 11899 by canonical direction or alias."""
    route = GREAT_LIFT_CAR_11899_ROUTE
    key = str(direction).strip().lower()
    canonical = route.direction_aliases.get(key, key)
    if canonical not in route.legs:
        raise KeyError(f"unknown Great Lift direction: {direction!r}")
    return route, route.legs[canonical]


class GreatLiftRideTracker(TransportRideTracker):
    """TransportRideTracker specialization for The Great Lift 11899 (GUID 16876).

    Reuses the entire ``TransportRideTracker`` state machine, anchor matching,
    phase math, and land-navigation lock from ``scripts/agent_wow_transport.py``
    without mutating or editing ``scripts/agent_wow_transport.py``.
    """

    def __init__(
        self,
        direction: str = "down",
        *,
        stage_pos_tol: float = 0.35,
        stage_yaw_tol: float = 0.15,
        berth_xyz_tol: float = 0.05,
        berth_yaw_tol: float = 0.01,
        max_anchor_age_ms: int = 80000,
    ) -> None:
        self.route, self.leg = get_great_lift_leg(direction)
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

    def expected_stop_name(self, action: str) -> str:
        """Return 'upper' or 'lower' for 'board' or 'exit' on this leg."""
        if action == "board":
            return "upper" if self.leg.direction == "down" else "lower"
        if action == "exit":
            return "lower" if self.leg.direction == "down" else "upper"
        raise ValueError(f"unknown action {action!r}")

    def live_car_base_xyzo(self, phase_ms: int) -> tuple[float, float, float, float]:
        """Return the animated car base XYZO at ``phase_ms``."""
        bx, by, _, byaw = GREAT_LIFT_11899_BASE_XYZO
        return (bx, by, great_lift_11899_car_z(phase_ms), byaw)

    def plan_board_motion(
        self,
        phase_ms: int,
        transport_guid: str,
        *,
        run_speed: float = 7.0,
    ) -> list[LiftMotionFrame]:
        """Build zero-fall, zero-forged-landing boarding frames from stage -> car center.

        Matches docs/269 & tools/asq_root/lift.go:
          1. Start forward on static Thousandneedleselevator.wmo (flags=FORWARD)
          2. Wait until radial distance <= ELEVATOR_CAR_DECK_RADIUS_YD (r <= 4.3 yd)
             so center ray is solidly over Elevatorcar.m2.vmo before sending 0x38D
             (MSG_MOVE_CHANGE_TRANSPORT) with MOVEMENTFLAG_ONTRANSPORT | FORWARD
             and exact deck Z = car_z + 0.039980.
          3. Heartbeat while walking to car center on deck.
          4. MSG_MOVE_STOP at car center with MOVEMENTFLAG_ONTRANSPORT.
        """
        if run_speed <= 0:
            raise ValueError("run_speed must be positive")
        if not transport_guid or str(transport_guid) == "0":
            raise ValueError("valid nonzero transport_guid required")
        stop = self.expected_stop_name("board")
        if not is_phase_in_window(phase_ms, self.leg.board_phase_window_ms, self.route.period_ms):
            raise ValueError(f"phase_ms={phase_ms} outside board window {self.leg.board_phase_window_ms}")
        if not is_great_lift_stationary_at(phase_ms, stop):
            raise ValueError(f"elevator not stationary at {stop} stop for phase_ms={phase_ms}")

        sx, sy, sz, yaw = self.leg.board_stage_xyzo
        cx, cy, _, _ = GREAT_LIFT_11899_BASE_XYZO
        total_dist = math.hypot(cx - sx, cy - sy)
        total_ms = int(round(1000.0 * total_dist / run_speed))
        # Rim crossing: static platform ends at r ~ 4.3 yd, deck reaches r ~ 4.4 yd.
        # Bind slightly inside the deck (r = 4.1 yd -> travel = total_dist - 4.1 yd).
        bind_dist = max(0.5, total_dist - 4.1)
        bind_ms = int(round(1000.0 * bind_dist / run_speed))
        hb_ms = min(total_ms - 60, bind_ms + 500)

        car_base = self.live_car_base_xyzo(phase_ms)
        deck_z = car_base[2] + ELEVATOR_CAR_DECK_LOCAL_Z
        ux, uy = (cx - sx) / total_dist, (cy - sy) / total_dist

        def pos_at(dt_ms: int, z_val: float) -> tuple[float, float, float, float]:
            d = min(total_dist, run_speed * dt_ms / 1000.0)
            return (round(sx + ux * d, 5), round(sy + uy * d, 5), round(z_val, 5), yaw)

        frames: list[LiftMotionFrame] = []
        # 1. Start forward on static WMO
        frames.append(
            LiftMotionFrame(
                offset_ms=0,
                opcode=OPCODE_MOVE_START_FORWARD,
                movement_flags=MOVEMENTFLAG_FORWARD,
                world_xyzo=(sx, sy, sz, yaw),
                transport_guid=None,
                local_xyzo=None,
                phase_ms=(phase_ms + 0) % self.route.period_ms,
                support_surface=ELEVATOR_STATION_WMO,
            )
        )
        # 2. Optional pre-rim heartbeat if bind_ms > 500
        if bind_ms > 500:
            frames.append(
                LiftMotionFrame(
                    offset_ms=500,
                    opcode=OPCODE_MOVE_HEARTBEAT,
                    movement_flags=MOVEMENTFLAG_FORWARD,
                    world_xyzo=pos_at(500, sz),
                    transport_guid=None,
                    local_xyzo=None,
                    phase_ms=(phase_ms + 500) % self.route.period_ms,
                    support_surface=ELEVATOR_STATION_WMO,
                )
            )
        # 3. CHNG_TRANSPORT bind onto Elevatorcar.m2.vmo
        bind_w = pos_at(bind_ms, deck_z)
        frames.append(
            LiftMotionFrame(
                offset_ms=bind_ms,
                opcode=OPCODE_MOVE_CHANGE_TRANSPORT,
                movement_flags=MOVEMENTFLAG_ONTRANSPORT | MOVEMENTFLAG_FORWARD,
                world_xyzo=bind_w,
                transport_guid=str(transport_guid),
                local_xyzo=world_to_transport_local(bind_w, car_base),
                phase_ms=(phase_ms + bind_ms) % self.route.period_ms,
                support_surface="Elevatorcar.m2.vmo",
            )
        )
        # 4. On-deck heartbeat before stopping
        if hb_ms > bind_ms + 100:
            hb_w = pos_at(hb_ms, deck_z)
            frames.append(
                LiftMotionFrame(
                    offset_ms=hb_ms,
                    opcode=OPCODE_MOVE_HEARTBEAT,
                    movement_flags=MOVEMENTFLAG_ONTRANSPORT | MOVEMENTFLAG_FORWARD,
                    world_xyzo=hb_w,
                    transport_guid=str(transport_guid),
                    local_xyzo=world_to_transport_local(hb_w, car_base),
                    phase_ms=(phase_ms + hb_ms) % self.route.period_ms,
                    support_surface="Elevatorcar.m2.vmo",
                )
            )
        # 5. Stop cleanly at car center
        stop_w = (round(cx, 5), round(cy, 5), round(deck_z, 5), yaw)
        end_phase = (phase_ms + total_ms) % self.route.period_ms
        if not is_great_lift_stationary_at(end_phase, stop):
            raise ValueError(f"boarding end_phase={end_phase} leaves {stop} stop window")
        frames.append(
            LiftMotionFrame(
                offset_ms=total_ms,
                opcode=OPCODE_MOVE_STOP,
                movement_flags=MOVEMENTFLAG_ONTRANSPORT,
                world_xyzo=stop_w,
                transport_guid=str(transport_guid),
                local_xyzo=world_to_transport_local(stop_w, car_base),
                phase_ms=end_phase,
                support_surface="Elevatorcar.m2.vmo",
            )
        )
        return frames

    def plan_disembark_motion(
        self,
        phase_ms: int,
        transport_guid: str,
        *,
        start_xy: tuple[float, float] | None = None,
        run_speed: float = 7.0,
    ) -> list[LiftMotionFrame]:
        """Build zero-fall disembark frames from car deck -> exit_stage_xyzo.

        Because Thousandneedleselevator.wmo Door A (upper) and Door E (lower) are
        separated by ~123 deg (not 90 deg like Thunder Bluff 4170), we perform an
        in-place MSG_MOVE_SET_FACING while stationary on the docked deck to align
        with Door E (exit_yaw), walk forward across the rim, emit MSG_MOVE_CHANGE_TRANSPORT
        with transport_guid='0' and local_xyzo == world_xyzo (Asq #333 invariant),
        and stop on static Thousandneedleselevator.wmo at exit_floor_z.
        """
        if run_speed <= 0:
            raise ValueError("run_speed must be positive")
        if not transport_guid or str(transport_guid) == "0":
            raise ValueError("valid nonzero transport_guid required")
        stop = self.expected_stop_name("exit")
        if not is_phase_in_window(phase_ms, self.leg.exit_phase_window_ms, self.route.period_ms):
            raise ValueError(f"phase_ms={phase_ms} outside exit window {self.leg.exit_phase_window_ms}")
        if not is_great_lift_stationary_at(phase_ms, stop):
            raise ValueError(f"elevator not stationary at {stop} stop for phase_ms={phase_ms}")

        cx, cy = start_xy if start_xy is not None else GREAT_LIFT_11899_BASE_XYZO[:2]
        ex, ey, ez, eyaw = self.leg.exit_stage_xyzo
        total_dist = math.hypot(ex - cx, ey - cy)
        if total_dist < 1.0:
            raise ValueError("invalid disembark distance")
        ux, uy = (ex - cx) / total_dist, (ey - cy) / total_dist
        car_base = self.live_car_base_xyzo(phase_ms)
        deck_z = car_base[2] + ELEVATOR_CAR_DECK_LOCAL_Z

        # Detach after stepping solidly onto static WMO floor (r >= 5.0 yd from car center)
        detach_dist = min(total_dist - 0.5, 5.1)
        turn_ms = 50
        walk_ms = int(round(1000.0 * total_dist / run_speed))
        detach_ms = turn_ms + int(round(1000.0 * detach_dist / run_speed))
        hb_ms = turn_ms + 500
        stop_ms = turn_ms + walk_ms

        end_phase = (phase_ms + stop_ms) % self.route.period_ms
        if not is_great_lift_stationary_at(end_phase, stop):
            raise ValueError(f"disembark end_phase={end_phase} leaves {stop} stop window")

        def pos_after_turn(walk_dt_ms: int, z_val: float) -> tuple[float, float, float, float]:
            d = min(total_dist, run_speed * walk_dt_ms / 1000.0)
            return (round(cx + ux * d, 5), round(cy + uy * d, 5), round(z_val, 5), eyaw)

        frames: list[LiftMotionFrame] = []
        # 1. Stationary turn on deck to face exit doorway center
        turn_w = (round(cx, 5), round(cy, 5), round(deck_z, 5), eyaw)
        frames.append(
            LiftMotionFrame(
                offset_ms=0,
                opcode=OPCODE_MOVE_SET_FACING,
                movement_flags=MOVEMENTFLAG_ONTRANSPORT,
                world_xyzo=turn_w,
                transport_guid=str(transport_guid),
                local_xyzo=world_to_transport_local(turn_w, car_base),
                phase_ms=phase_ms % self.route.period_ms,
                support_surface="Elevatorcar.m2.vmo",
            )
        )
        # 2. Start walking forward toward doorway while still ONTRANSPORT
        frames.append(
            LiftMotionFrame(
                offset_ms=turn_ms,
                opcode=OPCODE_MOVE_START_FORWARD,
                movement_flags=MOVEMENTFLAG_ONTRANSPORT | MOVEMENTFLAG_FORWARD,
                world_xyzo=turn_w,
                transport_guid=str(transport_guid),
                local_xyzo=world_to_transport_local(turn_w, car_base),
                phase_ms=(phase_ms + turn_ms) % self.route.period_ms,
                support_surface="Elevatorcar.m2.vmo",
            )
        )
        # 3. On-deck heartbeat before rim crossing
        if hb_ms < detach_ms - 50:
            hb_w = pos_after_turn(hb_ms - turn_ms, deck_z)
            frames.append(
                LiftMotionFrame(
                    offset_ms=hb_ms,
                    opcode=OPCODE_MOVE_HEARTBEAT,
                    movement_flags=MOVEMENTFLAG_ONTRANSPORT | MOVEMENTFLAG_FORWARD,
                    world_xyzo=hb_w,
                    transport_guid=str(transport_guid),
                    local_xyzo=world_to_transport_local(hb_w, car_base),
                    phase_ms=(phase_ms + hb_ms) % self.route.period_ms,
                    support_surface="Elevatorcar.m2.vmo",
                )
            )
        # 4. CHNG_TRANSPORT detach onto static WMO floor: guid='0', local_xyzo == world_xyzo (Asq #333)
        detach_w = pos_after_turn(detach_ms - turn_ms, ez)
        frames.append(
            LiftMotionFrame(
                offset_ms=detach_ms,
                opcode=OPCODE_MOVE_CHANGE_TRANSPORT,
                movement_flags=MOVEMENTFLAG_ONTRANSPORT | MOVEMENTFLAG_FORWARD,
                world_xyzo=detach_w,
                transport_guid="0",
                local_xyzo=detach_w,
                phase_ms=(phase_ms + detach_ms) % self.route.period_ms,
                support_surface=ELEVATOR_STATION_WMO,
            )
        )
        # 5. Stop on static WMO floor with ONTRANSPORT cleared
        stop_w = (round(ex, 5), round(ey, 5), round(ez, 5), eyaw)
        frames.append(
            LiftMotionFrame(
                offset_ms=stop_ms,
                opcode=OPCODE_MOVE_STOP,
                movement_flags=0,
                world_xyzo=stop_w,
                transport_guid=None,
                local_xyzo=None,
                phase_ms=end_phase,
                support_surface=ELEVATOR_STATION_WMO,
            )
        )
        return frames


def verify_great_lift_vmap_support(surface: Any) -> dict[str, Any]:
    """Offline VMap + LoS verification of Great Lift 11899 upper & lower station walkways."""
    cx, cy = GREAT_LIFT_11899_BASE_XYZO[:2]
    results: dict[str, Any] = {}
    for label, az_deg, floor_z, car_z, r_min in (
        ("upper_board", GREAT_LIFT_11899_UPPER_AZ_DEG, GREAT_LIFT_11899_UPPER_FLOOR_Z, GREAT_LIFT_11899_UPPER_CAR_Z, 4.5),
        ("lower_exit", GREAT_LIFT_11899_LOWER_AZ_DEG, GREAT_LIFT_11899_LOWER_FLOOR_Z, GREAT_LIFT_11899_LOWER_CAR_Z, 4.7),
    ):
        rad = math.radians(az_deg)
        dx, dy = math.cos(rad), math.sin(rad)
        rs = [round(r_min + 0.1 * k, 2) for k in range(int(round((8.5 - r_min) / 0.1)) + 1)]
        pts = [(cx + r * dx, cy + r * dy, floor_z) for r in rs]
        hits = surface.vmap.query_heights(1, pts, z_offset=0.6, max_dist=1.2)
        all_wmo = (
            len(hits) == len(pts)
            and all(
                h.get("hit")
                and h.get("model") == ELEVATOR_STATION_WMO
                and abs(float(h["z"]) - floor_z) < 0.005
                and float(h.get("slope_deg", 99.0)) < 1.0
                for h in hits
            )
        )
        los_ok = surface.line_of_sight(
            pts[-1],
            (cx, cy, car_z + ELEVATOR_CAR_DECK_LOCAL_Z),
            eye_height=1.0,
            target_height=1.0,
            use_cache=False,
        )
        results[label] = {
            "samples": len(pts),
            "r_range_yd": [rs[0], rs[-1]],
            "all_wmo_flat": bool(all_wmo),
            "floor_z": floor_z,
            "car_deck_z": round(car_z + ELEVATOR_CAR_DECK_LOCAL_Z, 5),
            "deck_minus_floor_z": round(car_z + ELEVATOR_CAR_DECK_LOCAL_Z - floor_z, 5),
            "line_of_sight": bool(los_ok),
        }
        if not (all_wmo and los_ok):
            raise RuntimeError(f"Great Lift VMap support verification failed for {label}: {results[label]}")
    return results
