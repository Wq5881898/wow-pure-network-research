"""Offline 3D route guard, indoor/portal constraints, and edge-graph linearization.

Implements cross-project navigation safety invariants distilled from WoW 3.3.5a
3D route verification (NAV-01, NAV-02, NAV-03, NAV-04, NAV-05, NAV-07):

- ``validate_route_polyline``: Enforces bidirectional slope limit (default 44 deg),
  exact 2D segment-to-circle exclusion checks, non-portal Z-step floor continuity,
  explicit ``map_id`` match, one-way portal blocking, and closed-door checks.
- ``simplify_and_verify_polyline``: Vertical-feature-preserving RDP simplification
  that always re-validates the final simplified polyline and falls back to the
  unsimplified safe polyline if simplification introduces any violation.
- ``ZGate``, ``PortalEdge``, ``IndoorRouteSpec``, ``resolve_indoor_step_constraints``,
  ``check_portal_transition``: Strict L1 indoor/stair/portal guards.
- ``linearize_draft_edges``: Traverses ``patrol-draft/v1`` route graphs by explicit
  ``edges`` order rather than raw ``waypoints`` array order.

Zero external dependencies; pure stdlib Python.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Mapping, Sequence


DEFAULT_MAX_SLOPE_DEG = 44.0
DEFAULT_EPSILON_YD = 2.0
DEFAULT_MIN_Z_FEATURE_YD = 2.5
MAX_INDOOR_ARRIVAL_RADIUS_YD = 1.65
MAX_INDOOR_RETRIES_PER_STEP = 2
DEFAULT_DOOR_CLEARANCE_XY = 2.5
DEFAULT_DOOR_MAX_Z_DELTA = 3.5


class RouteGuardError(ValueError):
    """Raised when route graph or indoor specification inputs are malformed."""


@dataclass(frozen=True)
class PortalEdge:
    """Explicit non-walkable portal transition between two waypoint indices."""

    from_idx: int
    to_idx: int
    bidirectional: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.from_idx, bool) or not isinstance(self.from_idx, int) or self.from_idx < 0:
            raise RouteGuardError(f"PortalEdge.from_idx must be a non-negative int, got {self.from_idx!r}")
        if isinstance(self.to_idx, bool) or not isinstance(self.to_idx, int) or self.to_idx < 0:
            raise RouteGuardError(f"PortalEdge.to_idx must be a non-negative int, got {self.to_idx!r}")
        if self.from_idx == self.to_idx:
            raise RouteGuardError(f"PortalEdge cannot self-loop at index {self.from_idx}")


@dataclass(frozen=True)
class ZGate:
    """Altitude-gated indoor constraint override (e.g., spiral staircase band)."""

    z_min: float | None = None
    z_max: float | None = None
    detour_strafe: bool = False
    arrival_radius_yd: float | None = None
    no_simplify: bool = True
    is_stair_gate: bool = False

    def __post_init__(self) -> None:
        for label, val in (
            ("z_min", self.z_min),
            ("z_max", self.z_max),
            ("arrival_radius_yd", self.arrival_radius_yd),
        ):
            if val is not None:
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                    raise RouteGuardError(f"ZGate.{label} must be finite, got {val!r}")
        if self.z_min is not None and self.z_max is not None and float(self.z_min) > float(self.z_max):
            raise RouteGuardError(f"ZGate.z_min ({self.z_min}) > z_max ({self.z_max})")
        if self.arrival_radius_yd is not None and float(self.arrival_radius_yd) <= 0.0:
            raise RouteGuardError(f"ZGate.arrival_radius_yd must be > 0, got {self.arrival_radius_yd!r}")

    def matches(self, z: float | None) -> bool:
        """Return True if altitude ``z`` falls within this gate's inclusive bounds."""
        if z is None or isinstance(z, bool) or not isinstance(z, (int, float)):
            return False
        zf = float(z)
        if not math.isfinite(zf):
            return False
        if self.z_min is not None and zf < float(self.z_min):
            return False
        if self.z_max is not None and zf > float(self.z_max):
            return False
        return True


@dataclass(frozen=True)
class IndoorRouteSpec:
    """Declarative specification for an L1 indoor / spiral-tower / narrow-ramp route."""

    key: str
    map_id: int
    waypoints_world: tuple[tuple[float, float, float | None], ...]
    display_name: str = ""
    zone_hash: int | None = None
    default_arrival_radius_yd: float = MAX_INDOOR_ARRIVAL_RADIUS_YD
    default_detour_strafe: bool = False
    z_gates: tuple[ZGate, ...] = ()
    portal_edges: tuple[PortalEdge, ...] = ()
    max_retries_per_step: int = MAX_INDOOR_RETRIES_PER_STEP
    no_simplify: bool = True

    def __post_init__(self) -> None:
        if not self.key or not str(self.key).strip():
            raise RouteGuardError("IndoorRouteSpec.key must be non-empty")
        if isinstance(self.map_id, bool) or not isinstance(self.map_id, int):
            raise RouteGuardError(f"IndoorRouteSpec.map_id must be int, got {self.map_id!r}")
        if len(self.waypoints_world) < 2:
            raise RouteGuardError("IndoorRouteSpec must have at least 2 waypoints")
        if (
            isinstance(self.default_arrival_radius_yd, bool)
            or not isinstance(self.default_arrival_radius_yd, (int, float))
            or not math.isfinite(float(self.default_arrival_radius_yd))
            or float(self.default_arrival_radius_yd) <= 0.0
        ):
            raise RouteGuardError("IndoorRouteSpec.default_arrival_radius_yd must be finite and > 0")
        if isinstance(self.max_retries_per_step, bool) or not isinstance(self.max_retries_per_step, int):
            raise RouteGuardError("IndoorRouteSpec.max_retries_per_step must be int")
        if self.max_retries_per_step < 1:
            raise RouteGuardError("IndoorRouteSpec.max_retries_per_step must be >= 1")
        n = len(self.waypoints_world)
        for pe in self.portal_edges:
            if not (0 <= pe.from_idx < n and 0 <= pe.to_idx < n):
                raise RouteGuardError(
                    f"PortalEdge ({pe.from_idx}, {pe.to_idx}) out of bounds for {n} waypoints"
                )


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def _coerce_points_xyz(points: Sequence[Sequence[float]]) -> list[tuple[float, float, float]] | None:
    if not isinstance(points, Sequence) or isinstance(points, (str, bytes)):
        return None
    out: list[tuple[float, float, float]] = []
    for pt in points:
        if not isinstance(pt, Sequence) or isinstance(pt, (str, bytes)) or len(pt) < 3:
            return None
        x, y, z = pt[0], pt[1], pt[2]
        if not (_is_finite_number(x) and _is_finite_number(y) and _is_finite_number(z)):
            return None
        out.append((float(x), float(y), float(z)))
    return out


def _coerce_portal_edge(raw: PortalEdge | Mapping[str, Any] | Sequence[int]) -> PortalEdge:
    if isinstance(raw, PortalEdge):
        return raw
    if isinstance(raw, Mapping):
        return PortalEdge(
            from_idx=int(raw["from_idx"]),
            to_idx=int(raw["to_idx"]),
            bidirectional=bool(raw.get("bidirectional", False)),
            note=str(raw.get("note", "")),
        )
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) == 2:
        return PortalEdge(from_idx=int(raw[0]), to_idx=int(raw[1]), bidirectional=False)
    raise RouteGuardError(f"Unsupported portal_edge entry: {raw!r}")


def _coerce_portal_edges(
    portal_edges: Sequence[PortalEdge | Mapping[str, Any] | Sequence[int]] | None,
) -> tuple[PortalEdge, ...]:
    if not portal_edges:
        return ()
    return tuple(_coerce_portal_edge(pe) for pe in portal_edges)


def check_portal_transition(
    edge_idx: int | tuple[int, int],
    forward: bool,
    portal_edges: Sequence[PortalEdge | Mapping[str, Any] | Sequence[int]] | None,
) -> dict[str, Any]:
    """Check whether traversing an edge hits a portal and whether traversal is permitted.

    - ``edge_idx`` may be an ``int`` ``i`` (edge between waypoint ``i`` and ``i + 1``)
      or an explicit ``(u, v)`` index pair.
    - When ``forward=True``, traverses ``i -> i + 1`` (or ``u -> v``).
    - When ``forward=False``, traverses ``i + 1 -> i`` (or ``v -> u``).

    Hard rules (NAV-05):
    - Portal edges NEVER permit straight-line XY walking (``walk_xy_allowed=False``).
    - Reversing a one-way portal (``bidirectional=False``) is hard-blocked with
      ``allowed=False, reason="portal_one_way_blocked"``.
    """
    if isinstance(edge_idx, (tuple, list)) and len(edge_idx) == 2:
        u, v = int(edge_idx[0]), int(edge_idx[1])
        step_from, step_to = (u, v) if forward else (v, u)
    elif not isinstance(edge_idx, bool) and isinstance(edge_idx, int) and edge_idx >= 0:
        step_from, step_to = (edge_idx, edge_idx + 1) if forward else (edge_idx + 1, edge_idx)
    else:
        raise RouteGuardError(f"Invalid edge_idx: {edge_idx!r}")

    edges = _coerce_portal_edges(portal_edges)
    for edge in edges:
        if edge.from_idx == step_from and edge.to_idx == step_to:
            return {
                "is_portal": True,
                "allowed": True,
                "walk_xy_allowed": False,
                "requires_portal_handler": True,
                "reason": "portal_transition_required",
                "step": (step_from, step_to),
                "portal": edge,
            }
        if edge.from_idx == step_to and edge.to_idx == step_from:
            if not edge.bidirectional:
                return {
                    "is_portal": True,
                    "allowed": False,
                    "walk_xy_allowed": False,
                    "requires_portal_handler": False,
                    "reason": "portal_one_way_blocked",
                    "step": (step_from, step_to),
                    "portal": edge,
                }
            return {
                "is_portal": True,
                "allowed": True,
                "walk_xy_allowed": False,
                "requires_portal_handler": True,
                "reason": "portal_transition_required",
                "step": (step_from, step_to),
                "portal": edge,
            }

    return {
        "is_portal": False,
        "allowed": True,
        "walk_xy_allowed": True,
        "requires_portal_handler": False,
        "reason": "walkable",
        "step": (step_from, step_to),
        "portal": None,
    }


def resolve_indoor_step_constraints(
    spec: IndoorRouteSpec,
    wp_xyz: Sequence[float | None] | float | None,
) -> dict[str, Any]:
    """Resolve effective L1 indoor constraints for a step waypoint (NAV-01 / NAV-04).

    Guarantees:
    - ``arrival_radius_yd <= 1.65``
    - ``max_retries_per_step <= 2``
    - Matching stair ``ZGate`` always disables simplification and detour strafing.
    """
    z_val: float | None = None
    if _is_finite_number(wp_xyz):
        z_val = float(wp_xyz)  # type: ignore[arg-type]
    elif isinstance(wp_xyz, Sequence) and not isinstance(wp_xyz, (str, bytes)) and len(wp_xyz) >= 3:
        if _is_finite_number(wp_xyz[2]):
            z_val = float(wp_xyz[2])  # type: ignore[arg-type]

    matched_idx: int | None = None
    raw_radius = float(spec.default_arrival_radius_yd)
    detour_strafe = bool(spec.default_detour_strafe)
    allow_simplify = not bool(spec.no_simplify)

    if z_val is not None:
        for idx, gate in enumerate(spec.z_gates):
            if gate.matches(z_val):
                matched_idx = idx
                if gate.arrival_radius_yd is not None:
                    raw_radius = float(gate.arrival_radius_yd)
                if gate.is_stair_gate:
                    detour_strafe = False
                    allow_simplify = False
                else:
                    detour_strafe = bool(gate.detour_strafe)
                    allow_simplify = (not bool(gate.no_simplify)) and (not bool(spec.no_simplify))
                    if not detour_strafe:
                        allow_simplify = False
                break

    arrival_radius_yd = min(raw_radius, MAX_INDOOR_ARRIVAL_RADIUS_YD)
    max_retries = min(int(spec.max_retries_per_step), MAX_INDOOR_RETRIES_PER_STEP)

    return {
        "arrival_radius_yd": round(arrival_radius_yd, 4),
        "detour_strafe": detour_strafe,
        "allow_simplify": allow_simplify,
        "max_retries_per_step": max_retries,
        "matched_z_gate": matched_idx,
    }


def _segment_closest_point_2d(
    px: float,
    py: float,
    qx: float,
    qy: float,
    cx: float,
    cy: float,
) -> tuple[float, float, float, float]:
    """Return ``(t, closest_x, closest_y, dist_2d)`` from point ``(cx, cy)`` to segment ``P->Q``."""
    dx = qx - px
    dy = qy - py
    len2 = dx * dx + dy * dy
    if len2 <= 1e-12:
        t = 0.0
    else:
        t = ((cx - px) * dx + (cy - py) * dy) / len2
        if t < 0.0:
            t = 0.0
        elif t > 1.0:
            t = 1.0
    sx = px + t * dx
    sy = py + t * dy
    return t, sx, sy, math.hypot(sx - cx, sy - cy)


def _iter_closed_doors(
    closed_doors: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    if not closed_doors:
        return []
    if isinstance(closed_doors, Mapping):
        if isinstance(closed_doors.get("visible_objects"), list):
            raw_list = closed_doors["visible_objects"]
            from_worldstate = True
        else:
            raw_list = [closed_doors]
            from_worldstate = False
    else:
        raw_list = list(closed_doors)
        from_worldstate = False

    out: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        if from_worldstate:
            if item.get("type_id") != 5 or not item.get("is_closed_door"):
                continue
        else:
            if "is_closed_door" in item and not item.get("is_closed_door"):
                continue
        pos = item.get("position_xyzo")
        if pos is None and isinstance(item.get("movement"), Mapping):
            pos = item["movement"].get("position_xyzo")
        if pos is None and "position_xyz" in item:
            pos = item.get("position_xyz")
        if isinstance(pos, Sequence) and not isinstance(pos, (str, bytes)) and len(pos) >= 3:
            if not (_is_finite_number(pos[0]) and _is_finite_number(pos[1]) and _is_finite_number(pos[2])):
                continue
            gx, gy, gz = float(pos[0]), float(pos[1]), float(pos[2])
        else:
            x_val = item.get("wx", item.get("x"))
            y_val = item.get("wy", item.get("y"))
            z_val = item.get("wz", item.get("z"))
            if not (_is_finite_number(x_val) and _is_finite_number(y_val)):
                continue
            gx, gy = float(x_val), float(y_val)
            gz = float(z_val) if _is_finite_number(z_val) else None
        out.append(
            {
                "guid": item.get("guid", item.get("id")),
                "entry": item.get("entry", 0),
                "x": gx,
                "y": gy,
                "z": gz,
                "clearance_xy": item.get("clearance_xy", item.get("radius_yd")),
                "max_z_delta": item.get("max_z_delta"),
            }
        )
    return out


def validate_route_polyline(
    points: Sequence[Sequence[float]],
    *,
    map_id: int | None = None,
    expected_map_id: int | None = None,
    max_slope_deg: float = DEFAULT_MAX_SLOPE_DEG,
    bidirectional: bool = True,
    exclusions: Sequence[Mapping[str, Any]] | None = None,
    portal_edges: Sequence[PortalEdge | Mapping[str, Any] | Sequence[int]] | None = None,
    max_z_step_yd: float | None = None,
    closed_doors: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    loop: bool = False,
    door_clearance_xy: float = DEFAULT_DOOR_CLEARANCE_XY,
    door_max_z_delta: float = DEFAULT_DOOR_MAX_Z_DELTA,
) -> dict[str, Any]:
    """Validate a 3D polyline against all NAV-02 / NAV-04 / NAV-05 admission rules.

    Checks performed:
    1. ``map_id`` matches ``expected_map_id`` when ``expected_map_id`` is provided.
    2. Bidirectional (or uphill-only) slope on every non-portal edge ``<= max_slope_deg``.
    3. Exact 2D segment-to-circle distance against all applicable ``exclusions`` (0 hits).
    4. Non-portal vertical step ``|dz| <= max_z_step_yd`` when ``max_z_step_yd`` is set.
    5. One-way ``portal_edges`` are never traversed in reverse; valid portal edges are
       exempted from walkable slope/exclusion/Z-step/door checks.
    6. No non-portal segment passes through any active ``closed_doors``.
    """
    pts = _coerce_points_xyz(points)
    if pts is None or len(pts) < 2:
        return {
            "ok": False,
            "reasons": ["invalid_points"],
            "map_id_ok": expected_map_id is None or (map_id is not None and int(map_id) == int(expected_map_id)),
            "slope_ok": False,
            "exclusions_ok": False,
            "z_continuity_ok": False,
            "closed_doors_ok": False,
            "portal_ok": False,
            "max_slope_deg_observed": 999.0,
            "max_z_step_yd_observed": 999.0,
            "length_2d_yd": 0.0,
            "edge_count": 0,
            "slope_violations": [],
            "exclusion_hits": [],
            "z_step_violations": [],
            "closed_door_hits": [],
            "blocked_portal_edges": [],
            "portal_edge_indices": [],
        }

    if not _is_finite_number(max_slope_deg) or float(max_slope_deg) < 0.0:
        raise RouteGuardError(f"max_slope_deg must be finite and >= 0, got {max_slope_deg!r}")
    if max_z_step_yd is not None and (not _is_finite_number(max_z_step_yd) or float(max_z_step_yd) < 0.0):
        raise RouteGuardError(f"max_z_step_yd must be finite and >= 0, got {max_z_step_yd!r}")

    slope_limit = float(max_slope_deg)
    z_step_limit = None if max_z_step_yd is None else float(max_z_step_yd)
    portals = _coerce_portal_edges(portal_edges)

    map_id_ok = True
    if expected_map_id is not None:
        if map_id is None or isinstance(map_id, bool) or int(map_id) != int(expected_map_id):
            map_id_ok = False

    effective_map_id = None
    if map_id is not None and not isinstance(map_id, bool):
        effective_map_id = int(map_id)
    elif expected_map_id is not None and not isinstance(expected_map_id, bool):
        effective_map_id = int(expected_map_id)

    # Pre-filter exclusions by map_id and bounding box for fast evaluation.
    active_exclusions: list[tuple[float, float, float, str]] = []
    if exclusions:
        min_x = min(p[0] for p in pts)
        max_x = max(p[0] for p in pts)
        min_y = min(p[1] for p in pts)
        max_y = max(p[1] for p in pts)
        for idx, raw_ex in enumerate(exclusions):
            if not isinstance(raw_ex, Mapping):
                continue
            ex_map = raw_ex.get("map_id")
            if ex_map is not None and effective_map_id is not None and int(ex_map) != effective_map_id:
                continue
            ex_x = raw_ex.get("wx", raw_ex.get("x"))
            ex_y = raw_ex.get("wy", raw_ex.get("y"))
            ex_r = raw_ex.get("radius_yd", raw_ex.get("radius", 0.0))
            if not (_is_finite_number(ex_x) and _is_finite_number(ex_y) and _is_finite_number(ex_r)):
                continue
            fx, fy, fr = float(ex_x), float(ex_y), float(ex_r)
            if fr < 0.0:
                continue
            if fx + fr < min_x or fx - fr > max_x or fy + fr < min_y or fy - fr > max_y:
                continue
            eid = str(raw_ex.get("id", raw_ex.get("name", f"exclusion_{idx}")))
            active_exclusions.append((fx, fy, fr, eid))

    active_doors = _iter_closed_doors(closed_doors)

    # Build edge list (consecutive segments + optional closing loop segment).
    edge_pairs: list[tuple[int, int]] = [(i, i + 1) for i in range(len(pts) - 1)]
    if loop and len(pts) >= 2 and pts[-1] != pts[0]:
        edge_pairs.append((len(pts) - 1, 0))

    max_slope_observed = 0.0
    max_z_step_observed = 0.0
    length_2d = 0.0
    slope_violations: list[dict[str, Any]] = []
    exclusion_hits: list[dict[str, Any]] = []
    z_step_violations: list[dict[str, Any]] = []
    closed_door_hits: list[dict[str, Any]] = []
    blocked_portal_edges: list[dict[str, Any]] = []
    portal_edge_indices: list[int] = []

    for edge_idx, (u, v) in enumerate(edge_pairs):
        portal_info = check_portal_transition((u, v), True, portals)
        if portal_info["is_portal"]:
            if not portal_info["allowed"]:
                blocked_portal_edges.append(
                    {
                        "edge_idx": edge_idx,
                        "from_idx": u,
                        "to_idx": v,
                        "reason": portal_info["reason"],
                    }
                )
            else:
                portal_edge_indices.append(edge_idx)
            continue

        p = pts[u]
        q = pts[v]
        d2 = math.hypot(q[0] - p[0], q[1] - p[1])
        dz = q[2] - p[2]
        abs_dz = abs(dz)
        length_2d += d2

        if abs_dz > max_z_step_observed:
            max_z_step_observed = abs_dz
        if z_step_limit is not None and abs_dz > z_step_limit:
            z_step_violations.append(
                {
                    "edge_idx": edge_idx,
                    "from_idx": u,
                    "to_idx": v,
                    "dz_yd": round(dz, 3),
                    "abs_dz_yd": round(abs_dz, 3),
                    "max_z_step_yd": z_step_limit,
                    "start": p,
                    "end": q,
                }
            )

        eff_dz = abs_dz if bidirectional else dz
        if eff_dz > 0.0:
            ang = math.degrees(math.atan2(eff_dz, d2))
            if ang > max_slope_observed:
                max_slope_observed = ang
            if ang > slope_limit:
                slope_violations.append(
                    {
                        "edge_idx": edge_idx,
                        "from_idx": u,
                        "to_idx": v,
                        "slope_deg": round(ang, 2),
                        "horiz_yd": round(d2, 3),
                        "dz_yd": round(dz, 3),
                        "start": p,
                        "end": q,
                    }
                )

        for ex_x, ex_y, ex_r, eid in active_exclusions:
            _t, sx, sy, dist = _segment_closest_point_2d(p[0], p[1], q[0], q[1], ex_x, ex_y)
            if dist <= ex_r:
                exclusion_hits.append(
                    {
                        "edge_idx": edge_idx,
                        "from_idx": u,
                        "to_idx": v,
                        "exclusion_id": eid,
                        "closest_xy": (round(sx, 3), round(sy, 3)),
                        "dist_yd": round(dist, 3),
                        "radius_yd": ex_r,
                    }
                )

        for door in active_doors:
            t, cx, cy, dist_xy = _segment_closest_point_2d(p[0], p[1], q[0], q[1], door["x"], door["y"])
            cz = p[2] + t * dz
            dz_door = 0.0 if door["z"] is None else abs(door["z"] - cz)
            clear = (
                float(door["clearance_xy"])
                if _is_finite_number(door["clearance_xy"])
                else float(door_clearance_xy)
            )
            max_dz = (
                float(door["max_z_delta"])
                if _is_finite_number(door["max_z_delta"])
                else float(door_max_z_delta)
            )
            if dist_xy <= clear and dz_door <= max_dz:
                closed_door_hits.append(
                    {
                        "edge_idx": edge_idx,
                        "from_idx": u,
                        "to_idx": v,
                        "guid": door["guid"],
                        "entry": door["entry"],
                        "dist_xy": round(dist_xy, 3),
                        "dz": round(dz_door, 3),
                        "position_xyz": (door["x"], door["y"], door["z"]),
                    }
                )

    slope_ok = not slope_violations
    exclusions_ok = not exclusion_hits
    z_continuity_ok = not z_step_violations
    closed_doors_ok = not closed_door_hits
    portal_ok = not blocked_portal_edges

    reasons: list[str] = []
    if not map_id_ok:
        reasons.append("map_id_mismatch")
    if not portal_ok:
        reasons.append("portal_one_way_blocked")
    if not slope_ok:
        reasons.append("slope_exceeded")
    if not exclusions_ok:
        reasons.append("exclusion_hit")
    if not z_continuity_ok:
        reasons.append("z_step_discontinuity")
    if not closed_doors_ok:
        reasons.append("closed_door_blocked")

    ok = not reasons
    return {
        "ok": ok,
        "reasons": reasons,
        "map_id_ok": map_id_ok,
        "slope_ok": slope_ok,
        "exclusions_ok": exclusions_ok,
        "z_continuity_ok": z_continuity_ok,
        "closed_doors_ok": closed_doors_ok,
        "portal_ok": portal_ok,
        "max_slope_deg_observed": round(max_slope_observed, 2),
        "max_z_step_yd_observed": round(max_z_step_observed, 3),
        "length_2d_yd": round(length_2d, 2),
        "edge_count": len(edge_pairs),
        "slope_violations": slope_violations,
        "exclusion_hits": exclusion_hits,
        "z_step_violations": z_step_violations,
        "closed_door_hits": closed_door_hits,
        "blocked_portal_edges": blocked_portal_edges,
        "portal_edge_indices": portal_edge_indices,
    }


def _rdp_simplify_preserving_z(
    points: list[tuple[float, float, float]],
    *,
    epsilon_yd: float,
    min_z_feature_yd: float | None,
) -> list[tuple[float, float, float]]:
    """RDP polyline simplification preserving 2D corners and >= ``min_z_feature_yd`` Z features."""
    if len(points) <= 2:
        return list(points)

    a = points[0]
    b = points[-1]
    best_idx = 0
    best_score = 0.0
    should_split = False

    for i in range(1, len(points) - 1):
        p = points[i]
        t, _sx, _sy, d_xy = _segment_closest_point_2d(a[0], a[1], b[0], b[1], p[0], p[1])
        z_interp = a[2] + t * (b[2] - a[2])
        d_z = abs(p[2] - z_interp)

        xy_trigger = d_xy > epsilon_yd
        z_trigger = min_z_feature_yd is not None and min_z_feature_yd > 0.0 and d_z >= min_z_feature_yd

        score_xy = (d_xy / epsilon_yd) if epsilon_yd > 0.0 else 0.0
        score_z = (d_z / min_z_feature_yd) if (min_z_feature_yd is not None and min_z_feature_yd > 0.0) else 0.0
        score = max(score_xy, score_z)

        if (xy_trigger or z_trigger) and score > best_score:
            best_score = score
            best_idx = i
            should_split = True

    if should_split:
        left = _rdp_simplify_preserving_z(
            points[: best_idx + 1],
            epsilon_yd=epsilon_yd,
            min_z_feature_yd=min_z_feature_yd,
        )
        right = _rdp_simplify_preserving_z(
            points[best_idx:],
            epsilon_yd=epsilon_yd,
            min_z_feature_yd=min_z_feature_yd,
        )
        return left[:-1] + right
    return [a, b]


def simplify_and_verify_polyline(
    points: Sequence[Sequence[float]],
    *,
    epsilon_yd: float = DEFAULT_EPSILON_YD,
    min_z_feature_yd: float | None = DEFAULT_MIN_Z_FEATURE_YD,
    allow_simplify: bool = True,
    map_id: int | None = None,
    expected_map_id: int | None = None,
    max_slope_deg: float = DEFAULT_MAX_SLOPE_DEG,
    bidirectional: bool = True,
    exclusions: Sequence[Mapping[str, Any]] | None = None,
    portal_edges: Sequence[PortalEdge | Mapping[str, Any] | Sequence[int]] | None = None,
    max_z_step_yd: float | None = None,
    closed_doors: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    loop: bool = False,
    door_clearance_xy: float = DEFAULT_DOOR_CLEARANCE_XY,
    door_max_z_delta: float = DEFAULT_DOOR_MAX_Z_DELTA,
) -> dict[str, Any]:
    """Simplify a 3D polyline while preserving Z features and re-verifying the final output (NAV-03).

    Guarantees:
    - If the original polyline is unsafe, fails cleanly with ``ok=False`` and ``points=[]``.
    - If simplification is disabled (e.g., indoor stair route or route with ``portal_edges``),
      returns the verified original polyline untouched.
    - Always runs ``validate_route_polyline`` on the **final simplified polyline**; if
      simplification introduces any slope, exclusion, Z-step, or door violation, falls back
      to the unsimplified safe original polyline with ``fallback_to_original=True``.
    """
    validate_kwargs: dict[str, Any] = {
        "map_id": map_id,
        "expected_map_id": expected_map_id,
        "max_slope_deg": max_slope_deg,
        "bidirectional": bidirectional,
        "exclusions": exclusions,
        "portal_edges": portal_edges,
        "max_z_step_yd": max_z_step_yd,
        "closed_doors": closed_doors,
        "loop": loop,
        "door_clearance_xy": door_clearance_xy,
        "door_max_z_delta": door_max_z_delta,
    }
    orig_check = validate_route_polyline(points, **validate_kwargs)
    if not orig_check["ok"]:
        return {
            "ok": False,
            "reason": "original_polyline_unsafe",
            "points": [],
            "used_simplified": False,
            "fallback_to_original": False,
            "validation": orig_check,
            "original_validation": orig_check,
            "simplified_validation": None,
        }

    orig_pts = _coerce_points_xyz(points)
    assert orig_pts is not None

    if not allow_simplify or portal_edges or len(orig_pts) <= 2 or float(epsilon_yd) <= 0.0:
        return {
            "ok": True,
            "reason": "simplification_disabled",
            "points": orig_pts,
            "used_simplified": False,
            "fallback_to_original": False,
            "validation": orig_check,
            "original_validation": orig_check,
            "simplified_validation": None,
        }

    # Pin vertices adjacent to sharp vertical steps (>= min_z_feature_yd) so stair/ledge
    # endpoints are preserved as mandatory anchors before running RDP per chunk.
    pinned: list[int] = [0]
    if min_z_feature_yd is not None and float(min_z_feature_yd) > 0.0:
        z_thresh = float(min_z_feature_yd)
        for i in range(1, len(orig_pts) - 1):
            prev_dz = abs(orig_pts[i][2] - orig_pts[i - 1][2])
            next_dz = abs(orig_pts[i + 1][2] - orig_pts[i][2])
            if prev_dz >= z_thresh or next_dz >= z_thresh:
                pinned.append(i)
    pinned.append(len(orig_pts) - 1)

    simplified: list[tuple[float, float, float]] = []
    for seg_start, seg_end in zip(pinned, pinned[1:]):
        chunk = _rdp_simplify_preserving_z(
            orig_pts[seg_start : seg_end + 1],
            epsilon_yd=float(epsilon_yd),
            min_z_feature_yd=None if min_z_feature_yd is None else float(min_z_feature_yd),
        )
        if simplified:
            simplified.extend(chunk[1:])
        else:
            simplified.extend(chunk)

    simp_check = validate_route_polyline(simplified, **validate_kwargs)
    if simp_check["ok"]:
        return {
            "ok": True,
            "reason": "simplified_verified",
            "points": simplified,
            "used_simplified": True,
            "fallback_to_original": False,
            "validation": simp_check,
            "original_validation": orig_check,
            "simplified_validation": simp_check,
        }

    return {
        "ok": True,
        "reason": "simplified_unsafe_fallback_to_original",
        "points": orig_pts,
        "used_simplified": False,
        "fallback_to_original": True,
        "validation": orig_check,
        "original_validation": orig_check,
        "simplified_validation": simp_check,
    }


def _extract_edge_pair(raw_edge: Any, waypoint_count: int) -> tuple[int, int]:
    if isinstance(raw_edge, Mapping):
        u = raw_edge.get("from_idx", raw_edge.get("from"))
        v = raw_edge.get("to_idx", raw_edge.get("to"))
    elif isinstance(raw_edge, Sequence) and not isinstance(raw_edge, (str, bytes)) and len(raw_edge) == 2:
        u, v = raw_edge[0], raw_edge[1]
    else:
        raise RouteGuardError(f"Invalid edge entry: {raw_edge!r}")
    if isinstance(u, bool) or isinstance(v, bool) or not isinstance(u, int) or not isinstance(v, int):
        raise RouteGuardError(f"Edge indices must be ints, got ({u!r}, {v!r})")
    if not (0 <= u < waypoint_count and 0 <= v < waypoint_count):
        raise RouteGuardError(f"Edge ({u}, {v}) out of range for {waypoint_count} waypoints")
    if u == v:
        raise RouteGuardError(f"Self-loop edge ({u}, {v}) is not allowed")
    return u, v


def linearize_draft_edges_with_meta(
    waypoints: Sequence[Any],
    edges: Sequence[Any] | None,
    *,
    loop: bool = False,
) -> tuple[list[Any], list[int], bool]:
    """Linearize a ``patrol-draft/v1`` waypoint+edge graph, returning ``(points, order, closed)``."""
    wp_list = list(waypoints)
    n = len(wp_list)
    if n == 0:
        if edges:
            raise RouteGuardError("Edges provided for empty waypoints list")
        return [], [], False

    if not edges:
        if loop and n < 2:
            raise RouteGuardError("Loop requires at least 2 waypoints")
        order = list(range(n))
        return wp_list, order, bool(loop and n >= 2)

    norm_edges: list[tuple[int, int]] = []
    seen_directed: set[tuple[int, int]] = set()
    referenced: set[int] = set()
    for raw_edge in edges:
        u, v = _extract_edge_pair(raw_edge, n)
        if (u, v) in seen_directed:
            continue
        seen_directed.add((u, v))
        norm_edges.append((u, v))
        referenced.add(u)
        referenced.add(v)

    # Pass 1: clean directed simple path or directed simple cycle.
    out_adj: dict[int, list[int]] = {u: [] for u in referenced}
    in_deg: dict[int, int] = {u: 0 for u in referenced}
    directed_simple = True
    for u, v in norm_edges:
        out_adj[u].append(v)
        in_deg[v] += 1
        if len(out_adj[u]) > 1 or in_deg[v] > 1:
            directed_simple = False

    if directed_simple:
        starts = sorted(u for u in referenced if in_deg[u] == 0)
        if len(starts) == 1:
            start: int | None = starts[0]
        elif len(starts) == 0:
            start = 0 if 0 in referenced else min(referenced)
        else:
            start = None

        if start is not None:
            order: list[int] = []
            visited: set[int] = set()
            cur: int | None = start
            closed = False
            while cur is not None and cur not in visited:
                visited.add(cur)
                order.append(cur)
                nxts = out_adj.get(cur)
                if not nxts:
                    break
                nxt = nxts[0]
                if nxt == start and len(order) >= 2:
                    closed = True
                    break
                cur = nxt
            if len(order) == len(referenced):
                if loop and not closed:
                    raise RouteGuardError("Edges graph is not a closed loop (loop=True)")
                return [wp_list[i] for i in order], order, closed

    # Pass 2: undirected simple path or cycle (tolerates flipped edge directions from manual edits).
    undir: dict[int, list[int]] = {u: [] for u in referenced}
    dir_out_map: dict[int, list[int]] = {}
    for u, v in norm_edges:
        dir_out_map.setdefault(u, []).append(v)
        if v not in undir[u]:
            undir[u].append(v)
        if u not in undir[v]:
            undir[v].append(u)

    max_deg = max(len(nbrs) for nbrs in undir.values())
    if max_deg > 2:
        raise RouteGuardError(
            f"Edges graph has branching node(s) (max degree {max_deg}) and cannot be linearized"
        )

    endpoints = sorted(u for u, nbrs in undir.items() if len(nbrs) == 1)
    if len(endpoints) == 2:
        start = 0 if 0 in endpoints else endpoints[0]
    elif len(endpoints) == 0:
        start = 0 if 0 in referenced else min(referenced)
    else:
        raise RouteGuardError(
            f"Edges graph is disconnected or malformed ({len(endpoints)} degree-1 endpoints)"
        )

    order = [start]
    visited = {start}
    first_candidates = [v for v in dir_out_map.get(start, ()) if v in undir[start]]
    cur = first_candidates[0] if first_candidates else undir[start][0]
    while cur not in visited:
        visited.add(cur)
        order.append(cur)
        next_candidates = [v for v in undir[cur] if v not in visited]
        if not next_candidates:
            break
        cur = next_candidates[0]

    if len(order) != len(referenced):
        raise RouteGuardError(
            f"Edges graph is disconnected: traversed {len(order)}/{len(referenced)} nodes"
        )

    closed = len(order) >= 2 and (start in undir[order[-1]])
    if loop and not closed:
        raise RouteGuardError("Edges graph is not a closed loop (loop=True)")
    return [wp_list[i] for i in order], order, closed


def linearize_draft_edges(
    waypoints: Sequence[Any],
    edges: Sequence[Any] | None,
    *,
    loop: bool = False,
) -> list[Any]:
    """Traverse ``patrol-draft/v1`` waypoints by explicit ``edges`` order (NAV-07)."""
    ordered_points, _order, _closed = linearize_draft_edges_with_meta(
        waypoints, edges, loop=loop
    )
    return ordered_points
