"""Unified surface height provider (.map + C++ vmaps) and motion solver.

Implements Phase 1A + 1B of docs/256_桥接重力与水陆运动规划_2026-12-10.md:
- Exact outdoor terrain height, triangle slope, and liquid depth from AzerothCore
  MAPS v9 (.map) files via OutdoorLiquidMap.terrain_sample().
- Exact indoor / building / bridge / cave collision height and surface normal
  from AzerothCore VMAP_4.8 (.vmtree/.vmtile/.vmo) via resident C++ vmap_query.
- AzerothCore Map::GetHeight fusion rule (Map.cpp:1156-1188) with layer-window
  safety guards so bridges/2nd-floor interiors are never snapped to terrain
  below and ceilings are never snapped to roofs above.
- Unified MotionSolver producing a single final trajectory (ground snapping,
  shallow-water wading on riverbed, deep-water swim submersion Z + swimSegments,
  climb slope diagnostics) with Phase 2 hooks reserved for FALLING / SLIDING.
"""
from __future__ import annotations

import atexit
import base64
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
from typing import Any, Callable

from agent_wow_liquid import OutdoorLiquidMap, SWIM_DEPTH
from agent_wow_worldstate import (
    DOOR_GAMEOBJECT_TYPES,
    GO_STATE_READY,
    TYPEID_GAMEOBJECT,
    door_blocks_segment,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_VMAP_BIN = REPO_ROOT / '.cache' / 'vmap_query'
DEFAULT_SWIM_SUBMERSION = 1.55  # Must be >= SWIM_DEPTH (1.523 yd for Orc male) so WoW client plays swim animation with zero shore Z pop
DEFAULT_MAX_CLIMB_SLOPE_DEG = 50.0  # Real WoW 3.3.5a client climb limit (~50 deg, stricter than mmaps 60 deg)
WOW_GRAVITY = 19.29110527038574  # AzerothCore MovementUtil.cpp:24
WOW_TERMINAL_VELOCITY = 60.148003  # AzerothCore MovementUtil.cpp
WOW_JUMP_VELOCITY = 7.955547  # WoW 3.3.5a upward jump velocity (wire zspeed = -7.955547)

# Exact WotLK 3.3.5a collision heights verified directly against local
# ChrRaces.dbc + CreatureDisplayInfo.dbc + CreatureModelData.dbc and Unit.cpp:17138-17161:
#   collisionHeight = scaleMod * modelData->CollisionHeight * modelData->Scale * displayInfo->scale
# Unit.cpp:4470 triggers swim at > 0.75 * collision_height; Object.cpp:1391,1421 uses GetCollisionHeight() for LoS.
# Keys: (race_id, gender) where gender 0 = male, 1 = female.
RACE_GENDER_COLLISION_HEIGHT: dict[tuple[int, int], float] = {
    (1, 0): 2.0310, (1, 1): 1.9130,   # Human (49/50)
    (2, 0): 2.0310, (2, 1): 2.0510,   # Orc (51/52)
    (3, 0): 1.6070, (3, 1): 1.5280,   # Dwarf (53/54)
    (4, 0): 2.4380, (4, 1): 2.2500,   # Night Elf (55/56)
    (5, 0): 1.8610, (5, 1): 1.8440,   # Undead (57/58)
    (6, 0): 2.2316, (6, 1): 2.6388,   # Tauren (59: 1.653*1.35 M, 60: 2.111*1.25 F)
    (7, 0): 1.2144, (7, 1): 1.2144,   # Gnome (1563/1564: 1.056*1.15 displayInfo.scale)
    (8, 0): 2.0310, (8, 1): 2.4270,   # Troll (1478/1479)
    (10, 0): 2.0310, (10, 1): 2.0310,  # Blood Elf (15476 M / 15475 F per ChrRaces.dbc)
    (11, 0): 2.5410, (11, 1): 2.4640,  # Draenei (16125/16126)
}

DISPLAY_ID_TO_RACE_GENDER: dict[int, tuple[int, int]] = {
    49: (1, 0), 50: (1, 1), 51: (2, 0), 52: (2, 1), 53: (3, 0), 54: (3, 1),
    55: (4, 0), 56: (4, 1), 57: (5, 0), 58: (5, 1), 59: (6, 0), 60: (6, 1),
    1563: (7, 0), 1564: (7, 1), 1478: (8, 0), 1479: (8, 1),
    15476: (10, 0), 15475: (10, 1), 16125: (11, 0), 16126: (11, 1),
}


def character_geometry_profile(
    *,
    race: int | None = None,
    gender: int = 0,
    display_id: int | None = None,
    native_display_id: int | None = None,
    scale: float = 1.0,
) -> dict[str, Any]:
    """Return DBC-exact collision_height, eye_height, swim_depth, swim_submersion for playable races."""
    key = None
    source = 'default_orc_male'
    if native_display_id is not None and int(native_display_id) in DISPLAY_ID_TO_RACE_GENDER:
        key = DISPLAY_ID_TO_RACE_GENDER[int(native_display_id)]
        source = 'native_display_id'
    elif display_id is not None and int(display_id) in DISPLAY_ID_TO_RACE_GENDER:
        key = DISPLAY_ID_TO_RACE_GENDER[int(display_id)]
        source = 'display_id'
    elif race is not None and (int(race), 1 if int(gender) else 0) in RACE_GENDER_COLLISION_HEIGHT:
        key = (int(race), 1 if int(gender) else 0)
        source = 'race_gender'
    base_h = RACE_GENDER_COLLISION_HEIGHT.get(key, 2.0310) if key is not None else 2.0310
    eff_scale = max(0.25, float(scale) if (isinstance(scale, (int, float)) and math.isfinite(scale) and scale > 0) else 1.0)
    col_h = round(max(0.5, base_h * eff_scale), 4)
    swim_depth = round(col_h * 0.75, 4)
    # +0.03 yd margin ensures liquid_z - z strictly exceeds 0.75 * collision_height
    # so the WoW 3.3.5a client enters horizontal swimming animation cleanly with zero shore Z pop.
    swim_submersion = round(swim_depth + 0.03, 4)
    return {
        'race': key[0] if key is not None else (int(race) if race is not None else None),
        'gender': key[1] if key is not None else (1 if int(gender) else 0),
        'display_id': int(display_id) if display_id else None,
        'native_display_id': int(native_display_id) if native_display_id else None,
        'scale': eff_scale,
        'source': source,
        'collision_height': col_h,
        'eye_height': col_h,  # AzerothCore Object.cpp:1391,1421 uses z += GetCollisionHeight()
        'swim_depth': swim_depth,
        'swim_submersion': swim_submersion,
    }


def swim_profile_for_character(*, race: int | None = None, gender: int = 0,
                               display_id: int | None = None,
                               native_display_id: int | None = None,
                               scale: float = 1.0) -> tuple[float, float]:
    """Return (swim_depth, swim_submersion) for any WotLK playable race/gender (Unit.cpp:4470)."""
    prof = character_geometry_profile(
        race=race,
        gender=gender,
        display_id=display_id,
        native_display_id=native_display_id,
        scale=scale,
    )
    return prof['swim_depth'], prof['swim_submersion']


def _to_wsl_path(path: Path | str) -> str:
    s = str(path)
    if s.startswith('/'):
        return s
    p = Path(s).resolve()
    drive = p.drive.rstrip(':').lower()
    if drive:
        rest = p.as_posix()[len(p.drive):]
        return f'/mnt/{drive}{rest}'
    return p.as_posix()


class VMapClient:
    """Resident JSONL client for probes/AgentWowVMap/vmap_query."""

    def __init__(self, vmaps_dir: str | Path, binary: str | Path | None = None,
                 *, wsl_distro: str = 'WoWLab', wsl_user: str = 'wowlab'):
        self.vmaps_dir = Path(vmaps_dir)
        self.binary = Path(binary) if binary else DEFAULT_VMAP_BIN
        self.wsl_distro = wsl_distro
        self.wsl_user = wsl_user
        self._proc: subprocess.Popen[str] | None = None
        atexit.register(self.close)

    def _build_cmd(self) -> list[str] | None:
        if os.name != 'nt':
            if self.binary.exists():
                return [str(self.binary), str(self.vmaps_dir)]
            return None
        # Windows: prefer native .exe if present, else invoke WSL binary seamlessly.
        exe = self.binary.with_suffix('.exe')
        if exe.exists():
            return [str(exe), str(self.vmaps_dir)]
        if self.binary.exists():
            return [
                'wsl.exe', '-d', self.wsl_distro, '-u', self.wsl_user, '--',
                _to_wsl_path(self.binary), _to_wsl_path(self.vmaps_dir),
            ]
        return None

    def available(self) -> bool:
        return self.vmaps_dir.exists() and self._build_cmd() is not None

    def _ensure_proc(self) -> subprocess.Popen[str] | None:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        cmd = self._build_cmd()
        if not cmd or not self.vmaps_dir.exists():
            return None
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        return self._proc

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write('{"quit":true}\n')
                proc.stdin.flush()
                proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def _request(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        line = json.dumps(payload, separators=(',', ':')) + '\n'
        for _attempt in range(2):
            proc = self._ensure_proc()
            if proc is None or proc.stdin is None or proc.stdout is None:
                return None
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
                raw = proc.stdout.readline()
                if not raw:
                    self.close()
                    continue
                return json.loads(raw)
            except Exception:
                self.close()
        return None

    def query_heights(self, map_id: int, points: list[tuple[float, float, float]],
                      *, z_offset: float = 0.6, max_dist: float = 6.0) -> list[dict[str, Any]]:
        if not points:
            return []
        resp = self._request({
            'map': int(map_id),
            'z_offset': float(z_offset),
            'max_dist': float(max_dist),
            'points': [[float(x), float(y), float(z)] for x, y, z in points],
        })
        if not resp or not resp.get('ok'):
            return [{'hit': False} for _ in points]
        results = resp.get('results') or []
        if len(results) != len(points):
            return [{'hit': False} for _ in points]
        return results

    def line_of_sight(self, map_id: int, start: tuple[float, float, float],
                      end: tuple[float, float, float], *,
                      ignore_m2: bool = False) -> bool | None:
        req: dict[str, Any] = {
            'cmd': 'los',
            'map': int(map_id),
            'from': [float(v) for v in start[:3]],
            'to': [float(v) for v in end[:3]],
        }
        if ignore_m2:
            req['ignore_m2'] = True
        resp = self._request(req)
        if not resp or not resp.get('ok'):
            return None
        return bool(resp.get('los'))


@dataclass(frozen=True)
class SurfaceSample:
    x: float
    y: float
    ref_z: float
    z: float
    source: str  # 'vmap' | 'map' | 'fallback_nav'
    normal_z: float = 1.0
    slope_deg: float = 0.0
    ground_z: float | None = None
    vmap_z: float | None = None
    vmap_model: str | None = None
    liquid_z: float | None = None
    liquid_kind: int | None = None
    water_depth: float = 0.0


class SurfaceProvider:
    """Fuses AzerothCore .map terrain + VMap raycasts via Map::GetHeight rules."""

    def __init__(self, *, map_id: int, maps_dir: str | Path | None = None,
                 vmaps_dir: str | Path | None = None,
                 vmap_client: VMapClient | None = None,
                 z_offset: float = 0.6, max_search_dist: float = 6.0,
                 window_down: float = 1.5, window_up: float = 0.65,
                 map_window_down: float = 0.75, map_window_up: float = 0.35,
                 foot_radius: float = 0.35):
        self.map_id = int(map_id)
        self.terrain = OutdoorLiquidMap(maps_dir, self.map_id) if maps_dir and Path(maps_dir).exists() else None
        if vmap_client is not None:
            self.vmap = vmap_client
        elif vmaps_dir and Path(vmaps_dir).exists():
            client = VMapClient(vmaps_dir)
            self.vmap = client if client.available() else None
        else:
            self.vmap = None
        self.z_offset = float(z_offset)
        self.max_search_dist = float(max_search_dist)
        self.window_down = float(window_down)
        self.window_up = float(window_up)
        self.map_window_down = float(map_window_down)
        self.map_window_up = float(map_window_up)
        self.foot_radius = float(foot_radius)
        self._los_cache: dict[tuple[int, int, int, int, int, int, bool], bool] = {}
        self._los_cache_max = 512

    def clear_los_cache(self) -> None:
        self._los_cache.clear()

    def line_of_sight(
        self,
        start: tuple[float, float, float] | list[float],
        end: tuple[float, float, float] | list[float],
        *,
        eye_height: float = 2.0310,
        target_height: float = 1.5,
        use_cache: bool = True,
        ignore_m2: bool = False,
    ) -> bool | None:
        """Query VMap 3D line-of-sight with quantized 0.25-yd caching.

        Returns None when VMap is unavailable so callers degrade safely.
        Offsets match AzerothCore WorldObject::IsWithinLOS (Object.cpp:1382-1427).
        `ignore_m2=True` maps to VMAP::ModelIgnoreFlags::M2 for Blizzlike open-world
        spell LoS (WorldConfig.cpp:536-537); default `False` checks all geometry.
        """
        if self.vmap is None or not callable(getattr(self.vmap, 'line_of_sight', None)):
            return None
        sx, sy, sz = float(start[0]), float(start[1]), float(start[2]) + float(eye_height)
        ex, ey, ez = float(end[0]), float(end[1]), float(end[2]) + float(target_height)
        ign = bool(ignore_m2)
        key = (
            round(sx * 4.0), round(sy * 4.0), round(sz * 4.0),
            round(ex * 4.0), round(ey * 4.0), round(ez * 4.0),
            ign,
        )
        if use_cache and key in self._los_cache:
            return self._los_cache[key]
        try:
            res = self.vmap.line_of_sight(self.map_id, (sx, sy, sz), (ex, ey, ez), ignore_m2=ign)
        except TypeError:
            res = self.vmap.line_of_sight(self.map_id, (sx, sy, sz), (ex, ey, ez))
        if res is None:
            return None
        if use_cache:
            if len(self._los_cache) >= self._los_cache_max:
                self._los_cache.clear()
            self._los_cache[key] = bool(res)
        return bool(res)

    def close(self) -> None:
        self._los_cache.clear()
        if self.vmap is not None:
            self.vmap.close()

    def sample_batch(self, points: list[tuple[float, float, float]]) -> list[SurfaceSample]:
        if not points:
            return []
        vmap_hits = (
            self.vmap.query_heights(self.map_id, points,
                                    z_offset=self.z_offset, max_dist=self.max_search_dist)
            if self.vmap is not None else [{'hit': False} for _ in points]
        )
        terrains = [
            self.terrain.terrain_sample(x, y) if self.terrain is not None else None
            for x, y, _ in points
        ]

        # Foot-cylinder perimeter fallback (4 rays at +/- foot_radius):
        # Only triggered on the rare points where center vmap ray missed AND
        # Detour is elevated > 0.35 yd above bare terrain (e.g. crate/barrel/rock edge).
        if self.vmap is not None and self.foot_radius > 0.0:
            rim_indices: list[int] = []
            rim_queries: list[tuple[float, float, float]] = []
            r = self.foot_radius
            for idx, ((x, y, ref_z), vhit, t) in enumerate(zip(points, vmap_hits, terrains)):
                if not vhit.get('hit') and t is not None and (ref_z - t['ground_z']) > 0.35:
                    rim_indices.append(idx)
                    rim_queries.extend([
                        (x + r, y, ref_z), (x - r, y, ref_z),
                        (x, y + r, ref_z), (x, y - r, ref_z),
                    ])
            if rim_queries:
                rim_hits = self.vmap.query_heights(
                    self.map_id, rim_queries,
                    z_offset=self.z_offset, max_dist=self.max_search_dist,
                )
                for k, orig_idx in enumerate(rim_indices):
                    ref_z = points[orig_idx][2]
                    map_z = terrains[orig_idx]['ground_z']
                    best_hit = None
                    for cand in rim_hits[k * 4:(k + 1) * 4]:
                        if not cand.get('hit'):
                            continue
                        cz = float(cand['z'])
                        if cz > map_z + 0.15 and (ref_z - self.window_down) <= cz <= (ref_z + self.window_up):
                            if best_hit is None or cz > float(best_hit['z']):
                                best_hit = cand
                    if best_hit is not None:
                        vmap_hits[orig_idx] = best_hit

        samples: list[SurfaceSample] = []
        for (x, y, ref_z), vhit, t in zip(points, vmap_hits, terrains):
            map_z = t['ground_z'] if t is not None else None
            map_nz = t['normal_z'] if t is not None else 1.0
            map_slope = t['slope_deg'] if t is not None else 0.0
            liquid_z = t['liquid_z'] if t is not None else None
            liquid_kind = t['liquid_kind'] if t is not None else None
            water_depth = t['water_depth'] if t is not None else 0.0

            vmap_z = float(vhit['z']) if vhit.get('hit') else None
            vmap_nz = float(vhit.get('normal_z', 1.0)) if vhit.get('hit') else 1.0
            vmap_slope = float(vhit.get('slope_deg', 0.0)) if vhit.get('hit') else 0.0
            vmap_model = vhit.get('model') if vhit.get('hit') else None

            # Layer-window guard:
            # - .map bare terrain only corrects Recast voxel float (<= 0.50 yd);
            #   if Detour is > 0.50 yd above bare terrain with no vmap hit, the
            #   character is stepping over a real prop (barrel/basket/rock/fence)
            #   whose edge the thin center ray missed — never pull into the prop!
            # - vmap hits are actual solid geometry, so they keep the wider window.
            map_ok = (map_z is not None
                      and (ref_z - self.map_window_down) <= map_z <= (ref_z + self.map_window_up))
            vmap_ok = (vmap_z is not None
                       and (ref_z - self.window_down) <= vmap_z <= (ref_z + self.window_up))

            # AzerothCore Map::GetHeight fusion (Map.cpp:1170-1188):
            if vmap_ok and map_ok:
                if vmap_z > map_z or abs(vmap_z - ref_z) < abs(map_z - ref_z):
                    z, source, nz, slope = vmap_z, 'vmap', vmap_nz, vmap_slope
                else:
                    z, source, nz, slope = map_z, 'map', map_nz, map_slope
            elif vmap_ok:
                z, source, nz, slope = vmap_z, 'vmap', vmap_nz, vmap_slope
            elif map_ok:
                z, source, nz, slope = map_z, 'map', map_nz, map_slope
            else:
                z, source, nz, slope = ref_z, 'fallback_nav', 1.0, 0.0

            samples.append(SurfaceSample(
                x=x, y=y, ref_z=ref_z, z=z, source=source,
                normal_z=nz, slope_deg=slope,
                ground_z=map_z, vmap_z=vmap_z, vmap_model=vmap_model,
                liquid_z=liquid_z, liquid_kind=liquid_kind, water_depth=water_depth,
            ))
        return samples


@dataclass
class TransportState:
    """Dynamic transport (elevator / zeppelin / boat) state (MOVEMENTFLAG_ONTRANSPORT)."""
    active: bool = False
    transport_guid: int = 0
    local_xyz: tuple[float, float, float] | None = None
    seat: int = 0


@dataclass
class FallState:
    """Persistent vertical motion state across waypoints and RPC segments (docs/256)."""
    active: bool = False
    vz: float = 0.0
    fall_time_ms: int = 0
    start_z: float = 0.0
    xyspeed: float = 0.0
    sin_angle: float = 0.0
    cos_angle: float = 1.0


@dataclass
class SolvedTrajectory:
    points: list[dict[str, float]]
    swim_segments: list[bool]
    states: list[str]
    sources: list[str]
    fall_segments: list[bool] = field(default_factory=list)
    fall_zspeeds: list[float] = field(default_factory=list)
    fall_step_ms: list[int] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    steep_steps: list[dict[str, Any]] = field(default_factory=list)
    door_blocks: list[dict[str, Any]] = field(default_factory=list)
    end_fall_state: FallState = field(default_factory=FallState)
    summary: dict[str, Any] = field(default_factory=dict)


def _normalize_door_objects(closed_doors: Any) -> Any:
    """Normalize worldstate dict, visible_objects list, or nearby_closed_doors summary list."""
    if closed_doors is None:
        return None
    if isinstance(closed_doors, dict):
        if 'visible_objects' in closed_doors:
            return closed_doors
        closed_doors = [closed_doors]
    normalized: list[dict[str, Any]] = []
    for item in closed_doors:
        if not isinstance(item, dict):
            continue
        if 'type_id' in item and 'is_closed_door' in item:
            normalized.append(item)
            continue
        # Support normalized dicts returned by nearby_closed_doors() without ever
        # treating an open/destroyed/non-door GameObject as closed.
        go_type = item.get('go_type')
        go_state = item.get('go_state')
        destroyed = bool(item.get('go_destroyed', False))
        is_closed = bool(
            go_type in DOOR_GAMEOBJECT_TYPES
            and go_state == GO_STATE_READY
            and not destroyed
        )
        normalized.append({
            **item,
            'type_id': TYPEID_GAMEOBJECT,
            'is_door': bool(go_type in DOOR_GAMEOBJECT_TYPES),
            'is_closed_door': is_closed,
        })
    return normalized


def check_path_doors(
    origin: list[float] | tuple[float, float, float],
    points: list[dict[str, float]],
    closed_doors: Any,
    *,
    clearance_xy: float = 2.5,
    max_z_delta: float = 3.5,
) -> list[dict[str, Any]]:
    """Check each path segment against decoded worldstate closed doors (G-08).

    Pure worldstate query via agent_wow_worldstate.door_blocks_segment; never
    queries, alters, or fabricates VMap hits.
    """
    if closed_doors is None or not points:
        return []
    door_source = _normalize_door_objects(closed_doors)
    if door_source is None:
        return []
    prev = [float(origin[0]), float(origin[1]), float(origin[2])]
    blocked_segments: list[dict[str, Any]] = []
    for idx, pt in enumerate(points):
        nxt = [float(pt['x']), float(pt['y']), float(pt['z'])]
        res = door_blocks_segment(
            door_source,
            prev,
            nxt,
            clearance_xy=clearance_xy,
            max_z_delta=max_z_delta,
        )
        if res['blocked']:
            blocked_segments.append({
                'index': idx,
                'start_xyz': list(prev),
                'end_xyz': list(nxt),
                'blockers': res['blockers'],
                'clearance_xy': res['clearance_xy'],
                'max_z_delta': res['max_z_delta'],
                'source': 'worldstate_gameobject',
            })
        prev = nxt
    return blocked_segments


class MotionSolver:
    """Unified Phase 1A+1B+2 trajectory solver with gravity/falling and SLIDING hook."""

    def __init__(self, surface: SurfaceProvider, *,
                 swim_depth: float = SWIM_DEPTH,
                 swim_submersion: float = DEFAULT_SWIM_SUBMERSION,
                 eye_height: float = 2.0310,
                 collision_height: float = 2.0310,
                 max_climb_slope_deg: float = DEFAULT_MAX_CLIMB_SLOPE_DEG,
                 max_bridge_step_dz: float = 2.95,
                 gravity: float = WOW_GRAVITY,
                 fall_dt: float = 0.05,
                 step_drop_threshold: float = 0.55,
                 drop_slope_threshold_deg: float = 50.0):
        self.surface = surface
        self.swim_depth = float(swim_depth)
        self.swim_submersion = float(swim_submersion)
        self.eye_height = float(eye_height)
        self.collision_height = float(collision_height)
        self.max_climb_slope_deg = float(max_climb_slope_deg)
        self.max_bridge_step_dz = float(max_bridge_step_dz)
        self.gravity = float(gravity)
        self.fall_dt = float(fall_dt)
        self.step_drop_threshold = float(step_drop_threshold)
        self.drop_slope_threshold_deg = float(drop_slope_threshold_deg)

    @property
    def map_id(self) -> int:
        return int(self.surface.map_id)

    def bind_character_profile(
        self,
        *,
        race: int | None = None,
        gender: int = 0,
        display_id: int | None = None,
        native_display_id: int | None = None,
        scale: float = 1.0,
    ) -> dict[str, Any]:
        """Bind race/gender/displayId/scale DBC swim depth and LoS eye height onto this solver."""
        prof = character_geometry_profile(
            race=race,
            gender=gender,
            display_id=display_id,
            native_display_id=native_display_id,
            scale=scale,
        )
        self.swim_depth = float(prof['swim_depth'])
        self.swim_submersion = float(prof['swim_submersion'])
        self.eye_height = float(prof['eye_height'])
        self.collision_height = float(prof['collision_height'])
        return prof

    def line_of_sight(
        self,
        start: tuple[float, float, float] | list[float],
        end: tuple[float, float, float] | list[float],
        *,
        target_height: float = 1.5,
        use_cache: bool = True,
        ignore_m2: bool = False,
    ) -> bool | None:
        return self.surface.line_of_sight(
            start,
            end,
            eye_height=self.eye_height,
            target_height=target_height,
            use_cache=use_cache,
            ignore_m2=ignore_m2,
        )

    def _is_bridge_above_water(self, sample: SurfaceSample) -> bool:
        return (sample.source == 'vmap'
                and sample.liquid_z is not None
                and sample.z >= sample.liquid_z + 0.25)

    def _is_deep_swim(self, sample: SurfaceSample) -> bool:
        if self._is_bridge_above_water(sample):
            return False
        if sample.liquid_z is None or sample.ground_z is None:
            return False
        return (sample.water_depth > self.swim_depth
                and (sample.ground_z - 0.8) <= sample.ref_z <= (sample.liquid_z + 1.0))

    def _is_shallow_wade(self, sample: SurfaceSample) -> bool:
        if self._is_bridge_above_water(sample):
            return False
        if sample.liquid_z is None or sample.ground_z is None:
            return False
        return (0.0 < sample.water_depth <= self.swim_depth
                and (sample.ground_z - 0.5) <= sample.ref_z <= (sample.liquid_z + 1.0))

    def _downhill_unit_xy(self, x: float, y: float, z: float | None = None,
                          eps: float = 0.25, *, prefer_vmap: bool = False) -> tuple[float, float] | None:
        """Steepest downhill horizontal unit vector on .map terrain or vmaps surface."""
        if prefer_vmap or self.surface.terrain is None:
            ref_z = float(z) if z is not None else 0.0
            probe_z = ref_z + 1.0
            nbrs = self.surface.sample_batch([
                (x + eps, y, probe_z),
                (x - eps, y, probe_z),
                (x, y + eps, probe_z),
                (x, y - eps, probe_z),
            ])
            def _h(sm: SurfaceSample) -> float | None:
                if sm.vmap_z is not None and sm.vmap_z <= probe_z:
                    return float(sm.vmap_z)
                if sm.ground_z is not None:
                    return float(sm.ground_z)
                return float(sm.z) if sm.source != 'fallback_nav' else None
            hz = [_h(s) for s in nbrs]
            if all(v is not None for v in hz):
                dz_dx = (hz[0] - hz[1]) / (2.0 * eps)  # type: ignore[operator]
                dz_dy = (hz[2] - hz[3]) / (2.0 * eps)  # type: ignore[operator]
                norm = math.hypot(dz_dx, dz_dy)
                if norm >= 1e-4:
                    return -dz_dx / norm, -dz_dy / norm
        if self.surface.terrain is None:
            return None
        xp = self.surface.terrain.terrain_sample(x + eps, y)
        xm = self.surface.terrain.terrain_sample(x - eps, y)
        yp = self.surface.terrain.terrain_sample(x, y + eps)
        ym = self.surface.terrain.terrain_sample(x, y - eps)
        if not (xp and xm and yp and ym):
            return None
        dz_dx = (xp['ground_z'] - xm['ground_z']) / (2.0 * eps)
        dz_dy = (yp['ground_z'] - ym['ground_z']) / (2.0 * eps)
        norm = math.hypot(dz_dx, dz_dy)
        if norm < 1e-4:
            return None
        return -dz_dx / norm, -dz_dy / norm

    def _surface_contact_z(self, sm: SurfaceSample, prev_z: float, cur_z: float, fallback_z: float) -> tuple[float, str]:
        """Anti-tunneling vertical-sweep contact height for [cur_z, prev_z].

        When falling fast (e.g. vz = -20 yd/s -> 1.0 yd per 50ms tick), the narrow
        steady-state map_window_up (0.35 yd) would miss a floor crossed mid-tick.
        Check raw vmap_z and ground_z directly against the swept vertical interval!
        """
        candidates: list[tuple[float, str]] = []
        if sm.vmap_z is not None and sm.vmap_z <= prev_z + 0.5:
            candidates.append((sm.vmap_z, 'vmap'))
        if sm.ground_z is not None and sm.ground_z <= prev_z + 0.5:
            candidates.append((sm.ground_z, 'map'))
        if candidates:
            # Highest physical surface below/at prev_z is the first contact.
            best_z, best_src = max(candidates, key=lambda item: item[0])
            return best_z, best_src
        if sm.source != 'fallback_nav':
            return sm.z, sm.source
        return fallback_z, 'fallback_nav'

    def _vertical_contact_ms(self, drop: float, vz: float, budget_ms: int) -> int:
        """Descending intersection with a fixed height, including terminal velocity."""
        terminal = WOW_TERMINAL_VELOCITY
        g = self.gravity
        to_terminal = max(0.0, (terminal + vz) / g)
        before_terminal = (terminal - vz) * to_terminal / 2
        if drop > before_terminal:
            seconds = to_terminal + (drop - before_terminal) / terminal
        else:
            seconds = (vz + math.sqrt(max(0.0, vz*vz + 2*g*drop))) / g
        return max(1, min(budget_ms, round(1000 * seconds)))

    def solve_fall_segment(self, start_xyz: list[float], target_xyz: list[float],
                           *, xy_speed: float = 7.0, allow_swim: bool = False,
                           initial_state: FallState | None = None,
                           initial_vz: float = 0.0,
                           max_fall_seconds: float = 6.0,
                           clamp_to_target_xy: bool = False) -> tuple[list[dict[str, Any]], FallState, dict[str, Any] | None]:
        """Fixed-timestep parabolic gravity integrator for ledges, high falls, and jumps.

        Uses true horizontal projectile inertia (vx, vy = xy_speed along heading)
        unless clamp_to_target_xy=True. Never penetrates ground (anti-tunneling
        vertical sweep); respects WoW terminal velocity and bridge 3.0-yd step cap;
        slides off unstandable >50-deg slopes; detects first contact with ground/water.
        """
        dt = self.fall_dt
        g = self.gravity
        sx, sy, sz = float(start_xyz[0]), float(start_xyz[1]), float(start_xyz[2])
        tx, ty, tz = float(target_xyz[0]), float(target_xyz[1]), float(target_xyz[2])
        dx, dy = tx - sx, ty - sy
        horiz_total = math.hypot(dx, dy)
        ux = dx / horiz_total if horiz_total > 1e-6 else 0.0
        uy = dy / horiz_total if horiz_total > 1e-6 else 0.0

        st = FallState(
            active=True,
            vz=initial_state.vz if (initial_state and initial_state.active) else float(initial_vz),
            fall_time_ms=initial_state.fall_time_ms if (initial_state and initial_state.active) else 0,
            start_z=initial_state.start_z if (initial_state and initial_state.active) else sz,
            xyspeed=xy_speed if horiz_total > 1e-4 else 0.0,
            sin_angle=uy,
            cos_angle=ux,
        )

        steps_out: list[dict[str, Any]] = []
        land_event: dict[str, Any] | None = None
        cur_x, cur_y, cur_z = sx, sy, sz
        traveled_xy = 0.0
        max_steps = max(1, int(math.ceil(max_fall_seconds / dt)))

        for _ in range(max_steps):
            # Sub-step dt if near terminal velocity so |dz| stays safely <= 2.5 yd (< bridge 3.0 yd cap).
            step_dt = dt if abs(st.vz) < 48.0 else min(dt, 2.4 / max(abs(st.vz), 1.0))
            step_ms = max(1, int(round(step_dt * 1000)))
            # Integrate on the same millisecond clock used by the Bridge.
            step_dt = step_ms / 1000.0
            st.fall_time_ms += step_ms
            prev_z = cur_z
            prev_x, prev_y = cur_x, cur_y
            prev_vz = st.vz
            st.vz = max(-WOW_TERMINAL_VELOCITY, st.vz - g * step_dt)
            cur_z += 0.5 * (prev_vz + st.vz) * step_dt
            if horiz_total > 1e-6:
                if clamp_to_target_xy:
                    if traveled_xy < horiz_total:
                        advance = min(horiz_total - traveled_xy, xy_speed * step_dt)
                        traveled_xy += advance
                        cur_x = sx + ux * traveled_xy
                        cur_y = sy + uy * traveled_xy
                else:
                    advance = xy_speed * step_dt
                    traveled_xy += advance
                    cur_x = sx + ux * traveled_xy
                    cur_y = sy + uy * traveled_xy

            # Query support at (cur_x, cur_y) using swept vertical interval.
            ref_probe = min(prev_z, max(cur_z, tz))
            sm = self.surface.sample_batch([(cur_x, cur_y, ref_probe)])[0]
            support_z, support_src = self._surface_contact_z(sm, prev_z, cur_z, tz)

            # Only a vertical step has a fixed support plane. Never shorten a
            # horizontal step while keeping the original (later) XY endpoint.
            vertical = cur_x == prev_x and cur_y == prev_y

            # Check deep-water entry (only when descending, or already submerged).
            if allow_swim and st.vz <= 0.0 and sm.liquid_z is not None and sm.ground_z is not None and sm.water_depth > self.swim_depth and not self._is_bridge_above_water(sm):
                swim_z = max(sm.ground_z + 0.25, sm.liquid_z - self.swim_submersion)
                if cur_z <= swim_z:
                    if vertical and prev_z >= swim_z:
                        actual_ms = self._vertical_contact_ms(prev_z-swim_z, prev_vz, step_ms)
                        st.fall_time_ms += actual_ms-step_ms
                        step_ms = actual_ms
                    cur_z = swim_z
                    steps_out.append({
                        'x': cur_x, 'y': cur_y, 'z': cur_z,
                        'falling': False, 'swim': True, 'state': 'swim',
                        'source': 'water_surface', 'fall_time_ms': st.fall_time_ms, 'vz': 0.0, 'step_ms': step_ms,
                    })
                    land_event = {'kind': 'enter_swim', 'fall_time_ms': st.fall_time_ms,
                                  'drop_z': round(st.start_z - cur_z, 3), 'pos': [cur_x, cur_y, cur_z]}
                    st = FallState(active=False)
                    break

            # Check solid ground/vmap contact while descending (never stops during upward jump rise).
            if st.vz <= 0.0 and cur_z <= support_z:
                if support_src not in ('map', 'vmap'):
                    raise ValueError('fall cannot land on unverified navigation height')
                if vertical and prev_z >= support_z:
                    actual_ms = self._vertical_contact_ms(prev_z-support_z, prev_vz, step_ms)
                    st.fall_time_ms += actual_ms-step_ms
                    step_ms = actual_ms
                    st.vz = max(-WOW_TERMINAL_VELOCITY, prev_vz - g*step_ms/1000.0)
                cur_z = support_z
                if support_src == 'map' and sm.source != 'map' and self.surface.terrain is not None:
                    t_hit = self.surface.terrain.terrain_sample(cur_x, cur_y)
                    if t_hit is not None:
                        sm = SurfaceSample(
                            x=cur_x, y=cur_y, ref_z=cur_z, z=cur_z, source='map',
                            normal_z=t_hit['normal_z'], slope_deg=t_hit['slope_deg'],
                            ground_z=t_hit['ground_z'], liquid_z=t_hit['liquid_z'],
                            liquid_kind=t_hit['liquid_kind'], water_depth=t_hit['water_depth'],
                        )
                elif support_src == 'vmap' and sm.source != 'vmap':
                    sm = self.surface.sample_batch([(cur_x, cur_y, cur_z)])[0]
                # Real WoW 3.3.5a client: cannot stop/stand on a slope > max_climb_slope_deg (~50 deg)
                # regardless of terrain (.map) or rock/roof (vmaps) material.
                # Slide downhill along steepest descent until reaching a standable surface (<= 50 deg) or water!
                slid_steps = 0
                slid_off_ledge = False
                if support_src in ('map', 'vmap') and sm.slope_deg > self.max_climb_slope_deg:
                    v_slide = max(5.0, min(14.0, abs(st.vz) * 0.5))
                    cur_src = support_src
                    slide_step_ms = max(1, int(round(dt * 1000)))
                    for _s in range(60):
                        dh_dir = self._downhill_unit_xy(cur_x, cur_y, cur_z, prefer_vmap=(cur_src == 'vmap'))
                        if dh_dir is None:
                            break
                        v_slide = min(14.0, v_slide + g * math.sin(math.radians(min(85.0, sm.slope_deg))) * dt)
                        tan_slope = max(0.5, math.tan(math.radians(min(82.0, sm.slope_deg))))
                        step_xy = min(v_slide * dt, 2.2 / tan_slope)
                        prev_slide_z = cur_z
                        next_x = cur_x + dh_dir[0] * step_xy
                        next_y = cur_y + dh_dir[1] * step_xy
                        sm_next = self.surface.sample_batch([(next_x, next_y, cur_z + 0.5)])[0]
                        next_z, next_src = self._surface_contact_z(sm_next, cur_z + 0.5, cur_z - 2.6, cur_z)
                        if next_src not in ('map', 'vmap'):
                            raise ValueError('slide lost physical surface')
                        if next_src == 'vmap' and sm_next.source != 'vmap':
                            sm_next = self.surface.sample_batch([(next_x, next_y, next_z)])[0]
                            if sm_next.source != 'vmap':
                                raise ValueError('slide VMap contact unconfirmed')
                        next_slope = sm_next.slope_deg
                        if next_src == 'map' and self.surface.terrain is not None:
                            t_slide = self.surface.terrain.terrain_sample(next_x, next_y)
                            if t_slide is not None:
                                next_z = float(t_slide['ground_z'])
                                next_slope = float(t_slide['slope_deg'])
                                sm_next = SurfaceSample(
                                    x=next_x, y=next_y, ref_z=next_z, z=next_z, source='map',
                                    normal_z=t_slide['normal_z'], slope_deg=next_slope,
                                    ground_z=t_slide['ground_z'], liquid_z=t_slide['liquid_z'],
                                    liquid_kind=t_slide['liquid_kind'], water_depth=t_slide['water_depth'],
                                )
                        # Real WoW 3.3.5a client collides with solid M2/WMO walls (e.g. hollow giant
                        # tree trunks/rocks) during steep-slope slides; never phase through a VMap wall
                        # into a sealed interior disconnected from the navmesh.
                        if (step_xy > 0.05
                                and self.surface.line_of_sight(
                                    (cur_x, cur_y, cur_z),
                                    (next_x, next_y, next_z),
                                    eye_height=1.0,
                                    target_height=1.0,
                                    ignore_m2=False,
                                ) is False):
                            raise ValueError('slide blocked by VMap obstacle')
                        if prev_slide_z - next_z > 2.6:
                            # Slid off the edge of a steep cliff/rock: advance along downhill and resume gravity free-fall.
                            slid_off_ledge = True
                            last_z = float(steps_out[-1]['z']) if steps_out else prev_z
                            cur_x, cur_y = next_x, next_y
                            cur_z = min(last_z, max(next_z, last_z - 2.4))
                            sx, sy = cur_x, cur_y
                            traveled_xy = 0.0
                            ux, uy = dh_dir[0], dh_dir[1]
                            horiz_total = 0.0
                            clamp_to_target_xy = False
                            xy_speed = v_slide
                            steps_out.append({
                                'x': cur_x, 'y': cur_y, 'z': cur_z,
                                'falling': True, 'swim': False, 'state': 'falling',
                                'source': 'gravity', 'fall_time_ms': st.fall_time_ms,
                                'vz': round(st.vz, 3), 'step_ms': slide_step_ms,
                            })
                            st.fall_time_ms += slide_step_ms
                            break
                        slide_vz_down = max(0.0, (prev_slide_z - next_z) / dt)
                        steps_out.append({
                            'x': cur_x, 'y': cur_y, 'z': cur_z,
                            'falling': True, 'swim': False, 'state': 'sliding',
                            'source': cur_src, 'fall_time_ms': st.fall_time_ms,
                            'vz': round(-min(WOW_TERMINAL_VELOCITY, slide_vz_down), 3),
                            # First contact ends the adaptive free-fall tick. Only the
                            # next position is reached after a full slide tick.
                            'step_ms': slide_step_ms if slid_steps else step_ms,
                        })
                        slid_steps += 1
                        st.fall_time_ms += slide_step_ms
                        cur_x, cur_y = next_x, next_y
                        cur_z = next_z
                        cur_src = next_src
                        # Check if sliding entered deep water
                        if allow_swim and sm_next.liquid_z is not None and sm_next.water_depth > self.swim_depth:
                            swim_z = max((sm_next.ground_z or cur_z) + 0.25, sm_next.liquid_z - self.swim_submersion)
                            if cur_z <= swim_z:
                                cur_z = swim_z
                                steps_out.append({
                                    'x': cur_x, 'y': cur_y, 'z': cur_z,
                                    'falling': False, 'swim': True, 'state': 'swim',
                                    'source': 'water_surface', 'fall_time_ms': st.fall_time_ms, 'vz': 0.0, 'step_ms': slide_step_ms,
                                })
                                land_event = {'kind': 'enter_swim', 'fall_time_ms': st.fall_time_ms,
                                              'slid_steps': slid_steps,
                                              'drop_z': round(st.start_z - cur_z, 3), 'pos': [cur_x, cur_y, cur_z]}
                                st = FallState(active=False)
                                return steps_out, st, land_event
                        sm = sm_next
                        support_src = next_src
                        if next_src in ('map', 'vmap') and next_slope <= self.max_climb_slope_deg:
                            break
                if slid_off_ledge:
                    continue

                if (sm.source != support_src or not math.isfinite(sm.slope_deg)
                        or sm.slope_deg > self.max_climb_slope_deg):
                    raise ValueError('slide ended without a verified standable surface')
                land_state = 'wade' if self._is_shallow_wade(sm) else 'ground'
                steps_out.append({
                    'x': cur_x, 'y': cur_y, 'z': cur_z,
                    'falling': False, 'swim': False, 'state': land_state,
                    'source': support_src, 'fall_time_ms': st.fall_time_ms, 'vz': 0.0,
                    'step_ms': slide_step_ms if slid_steps else step_ms,
                })
                land_event = {'kind': 'fall_land', 'fall_time_ms': st.fall_time_ms,
                              'slid_steps': slid_steps,
                              'drop_z': round(st.start_z - cur_z, 3), 'pos': [cur_x, cur_y, cur_z]}
                st = FallState(active=False)
                break

            steps_out.append({
                'x': cur_x, 'y': cur_y, 'z': cur_z,
                'falling': True, 'swim': False, 'state': 'falling',
                'source': 'gravity', 'fall_time_ms': st.fall_time_ms, 'vz': round(st.vz, 3), 'step_ms': step_ms,
            })

        return steps_out, st, land_event

    def solve_jump_trajectory(self, origin: list[float] | tuple[float, float, float],
                              *, heading: float = 0.0, xy_speed: float = 0.0,
                              allow_swim: bool = True,
                              jump_velocity: float = WOW_JUMP_VELOCITY,
                              max_jump_seconds: float = 6.0) -> SolvedTrajectory:
        """Solve a full parabolic jump arc (MSG_MOVE_JUMP -> FALLING -> FALL_LAND/SWIM)."""
        ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
        # Max horizontal reach over max_jump_seconds along heading
        max_horiz = max(0.0, float(xy_speed)) * max_jump_seconds
        tx = ox + math.cos(heading) * max_horiz
        ty = oy + math.sin(heading) * max_horiz
        steps, end_st, land_ev = self.solve_fall_segment(
            [ox, oy, oz], [tx, ty, oz],
            xy_speed=float(xy_speed),
            allow_swim=allow_swim,
            initial_vz=float(jump_velocity),
            max_fall_seconds=max_jump_seconds,
        )
        points = [{'x': s['x'], 'y': s['y'], 'z': s['z']} for s in steps]
        swim_segs = [bool(s['swim']) for s in steps]
        fall_segs = [bool(s['falling']) for s in steps]
        fall_zspeeds = [float(-s['vz']) if s['falling'] else 0.0 for s in steps]
        fall_step_ms = [int(s.get('step_ms') or 50) for s in steps]
        states = [s['state'] for s in steps]
        sources = [s['source'] for s in steps]
        events: list[dict[str, Any]] = [{'index': 0, 'kind': 'jump_start', 'from_z': round(oz, 3), 'vz0': round(jump_velocity, 3)}]
        if land_ev is not None:
            events.append({'index': max(0, len(points) - 1), **land_ev})
        apex_z = max([oz] + [p['z'] for p in points])
        return SolvedTrajectory(
            points=points,
            swim_segments=swim_segs,
            states=states,
            sources=sources,
            fall_segments=fall_segs,
            fall_zspeeds=fall_zspeeds,
            fall_step_ms=fall_step_ms,
            events=events,
            end_fall_state=end_st,
            summary={
                'total_points': len(points),
                'apex_z': round(apex_z, 4),
                'apex_gain': round(apex_z - oz, 4),
                'fall_events': 1,
                'fall_points': sum(fall_segs),
                'swim_legs': sum(swim_segs),
                'land_kind': land_ev['kind'] if land_ev else 'airborne',
            },
        )

    def solve_path(self, origin: list[float] | tuple[float, float, float],
                   points: list[dict[str, float]],
                   *, allow_swim: bool = False,
                   snap_ground: bool = True,
                   enable_gravity: bool = False,
                   run_speed: float = 7.0,
                   fall_state: FallState | None = None,
                   on_transport: bool = False,
                   transport_state: TransportState | None = None,
                   reject_steep_climb: bool = False,
                   closed_doors: Any = None,
                   reject_closed_doors: bool = False,
                   door_clearance_xy: float = 2.5,
                   door_max_z_delta: float = 3.5) -> SolvedTrajectory:
        if not points:
            return SolvedTrajectory(points=[], swim_segments=[], states=[], sources=[],
                                    fall_segments=[], events=[], steep_steps=[], door_blocks=[],
                                    end_fall_state=fall_state or FallState(),
                                    summary={'total_points': 0, 'fall_events': 0, 'fall_points': 0,
                                             'door_blocked': False, 'door_block_count': 0})

        if closed_doors is not None and reject_closed_doors:
            pre_door_blocks = check_path_doors(
                origin,
                points,
                closed_doors,
                clearance_xy=door_clearance_xy,
                max_z_delta=door_max_z_delta,
            )
            if pre_door_blocks:
                first_block = pre_door_blocks[0]
                guids = ','.join(str(b.get('guid') or '') for b in first_block['blockers'])
                raise ValueError(
                    f"path blocked by closed door at idx={first_block['index']} (guids={guids})"
                )

        # Dynamic transport guard (elevator / zeppelin / boat):
        # Never snap a character on a moving transport down to static .map/vmaps below!
        if on_transport or (transport_state is not None and transport_state.active):
            passthrough = [{**p, 'x': float(p['x']), 'y': float(p['y']), 'z': float(p['z'])} for p in points]
            n = len(passthrough)
            return SolvedTrajectory(
                points=passthrough,
                swim_segments=[False] * n,
                states=['transport'] * n,
                sources=['transport'] * n,
                fall_segments=[False] * n,
                events=[],
                steep_steps=[],
                end_fall_state=FallState(active=False),
                summary={
                    'total_points': n, 'map_snapped': 0, 'vmap_snapped': 0,
                    'water_surface': 0, 'fallback_nav': 0, 'wade_points': 0,
                    'swim_legs': 0, 'fall_events': 0, 'fall_points': 0,
                    'transport_points': n, 'steep_count': 0, 'max_z_delta': 0.0,
                },
            )

        # Build query list: endpoints + segment midpoints (for exact shore/swim transitions).
        endpoints = [(float(p['x']), float(p['y']), float(p['z'])) for p in points]
        mids: list[tuple[float, float, float]] = []
        prev = (float(origin[0]), float(origin[1]), float(origin[2]))
        for ep in endpoints:
            mids.append(((prev[0] + ep[0]) * 0.5, (prev[1] + ep[1]) * 0.5, (prev[2] + ep[2]) * 0.5))
            prev = ep

        all_samples = self.surface.sample_batch(endpoints + mids)
        ep_samples = all_samples[:len(endpoints)]
        mid_samples = all_samples[len(endpoints):]

        out_points: list[dict[str, float]] = []
        swim_segs: list[bool] = []
        fall_segs: list[bool] = []
        fall_zspeeds: list[float] = []
        fall_step_ms: list[int] = []
        states: list[str] = []
        sources: list[str] = []
        events: list[dict[str, Any]] = []
        steep_steps: list[dict[str, Any]] = []

        prev_xyz = [float(origin[0]), float(origin[1]), float(origin[2])]
        prev_in_water = self._is_deep_swim(self.surface.sample_batch([tuple(prev_xyz)])[0]) if enable_gravity else False
        cur_fall = FallState(**vars(fall_state)) if fall_state is not None else FallState()
        max_z_delta = 0.0
        counts = {'map': 0, 'vmap': 0, 'water_surface': 0, 'fallback_nav': 0,
                  'gravity': 0, 'wade': 0, 'swim_legs': 0, 'fall_events': 0, 'fall_points': 0}
        airborne_skip: tuple[float, float, float, float, float] | None = None  # (ox, oy, ux, uy, proj_end)

        for idx, (orig_pt, s, ms) in enumerate(zip(points, ep_samples, mid_samples)):
            if airborne_skip is not None:
                aox, aoy, aux, auy, proj_end = airborne_skip
                proj = (s.x - aox) * aux + (s.y - aoy) * auy
                if proj < proj_end + 0.1:
                    continue
                airborne_skip = None
            swim_leg = bool(allow_swim and (self._is_deep_swim(ms) or self._is_deep_swim(s)))
            if allow_swim and self._is_deep_swim(s):
                state = 'swim'
                source = 'water_surface'
                target_z = max(s.ground_z + 0.25, s.liquid_z - self.swim_submersion)
            elif self._is_shallow_wade(s) and snap_ground:
                state = 'wade'
                source = 'map'
                target_z = s.ground_z
                counts['wade'] += 1
            else:
                state = 'ground'
                source = s.source if snap_ground else 'fallback_nav'
                target_z = s.z if snap_ground else s.ref_z

            dh = math.hypot(s.x - prev_xyz[0], s.y - prev_xyz[1])
            dz_step = target_z - prev_xyz[2]

            # Phase 2: trigger true horizontal-projectile falling when stepping off a sharp ledge
            # (including stepping off a dry ledge/cliff into deep water!).
            # Trigger on either steep step drop OR stepping onto an unstandable downhill slope (>50 deg).
            drop_angle = math.degrees(math.atan2(-dz_step, dh)) if (dz_step < 0 and dh > 1e-4) else (90.0 if dz_step < 0 else 0.0)
            steep_downhill = (dz_step < -0.25 and (drop_angle > self.drop_slope_threshold_deg or (s.source == 'map' and s.slope_deg > self.max_climb_slope_deg)))
            should_fall = (
                enable_gravity
                and not prev_in_water
                and (cur_fall.active or steep_downhill or (dz_step < -self.step_drop_threshold and drop_angle > self.drop_slope_threshold_deg))
            )
            if should_fall:
                fall_steps, cur_fall, land_ev = self.solve_fall_segment(
                    prev_xyz, [s.x, s.y, target_z],
                    xy_speed=run_speed, allow_swim=allow_swim, initial_state=cur_fall,
                    clamp_to_target_xy=False,
                )
                counts['fall_events'] += 1
                events.append({'index': len(out_points), 'kind': 'fall_start', 'from_z': round(prev_xyz[2], 3)})
                for fs in fall_steps:
                    out_points.append({'x': fs['x'], 'y': fs['y'], 'z': fs['z']})
                    swim_segs.append(bool(fs['swim']))
                    fall_segs.append(bool(fs['falling']))
                    fall_zspeeds.append(float(-fs['vz']) if fs['falling'] else 0.0)
                    fall_step_ms.append(int(fs.get('step_ms') or 50))
                    states.append(fs['state'])
                    sources.append(fs['source'])
                    counts[fs['source']] = counts.get(fs['source'], 0) + 1
                    if fs['falling']:
                        counts['fall_points'] += 1
                    if fs['swim']:
                        counts['swim_legs'] += 1
                if land_ev is not None:
                    events.append({'index': len(out_points) - 1, **land_ev})
                if fall_steps:
                    land_x, land_y, land_z = fall_steps[-1]['x'], fall_steps[-1]['y'], fall_steps[-1]['z']
                    fdx, fdy = land_x - prev_xyz[0], land_y - prev_xyz[1]
                    flen = math.hypot(fdx, fdy)
                    if flen > 0.2:
                        airborne_skip = (prev_xyz[0], prev_xyz[1], fdx / flen, fdy / flen, flen)
                    prev_xyz = [land_x, land_y, land_z]
                    prev_in_water = bool(fall_steps[-1]['swim'])
                continue

            # Guard bridge 3.0-yard single-step vertical limit for non-falling steps.
            if abs(target_z - prev_xyz[2]) > self.max_bridge_step_dz:
                target_z = s.ref_z
                source = 'fallback_nav'

            dz_corr = abs(target_z - s.ref_z)
            if dz_corr > max_z_delta:
                max_z_delta = dz_corr

            # Check ascending slope against real WoW client walkable climb threshold (~50 deg),
            # including segment midpoint (G-06) to prevent cutting across steep ridges.
            dz_step = target_z - prev_xyz[2]
            mid_steep = False
            mid_slope_deg = 0.0
            if dh > 0.2:
                ms = mid_samples[idx]
                mid_z = ms.vmap_z if (ms.vmap_z is not None and (ms.ground_z is None or ms.vmap_z >= ms.ground_z)) else ms.ground_z
                if (
                    mid_z is not None
                    and abs(float(mid_z) - float(ms.ref_z)) <= 3.0
                    and (float(mid_z) > prev_xyz[2] + 0.15 or target_z > float(mid_z) + 0.15)
                ):
                    mid_step_slope = math.degrees(math.atan2(max(0.0, float(mid_z) - prev_xyz[2]), max(dh * 0.5, 1e-4)))
                    if mid_step_slope > self.max_climb_slope_deg or (ms.source in ('map', 'vmap') and ms.slope_deg > self.max_climb_slope_deg):
                        mid_steep = True
                        mid_slope_deg = max(float(ms.slope_deg), mid_step_slope)
            if (dh > 0.05 and dz_step > 0.15) or mid_steep:
                step_slope = math.degrees(math.atan2(max(0.0, dz_step), max(dh, 1e-4)))
                if step_slope > self.max_climb_slope_deg or (s.source in ('map', 'vmap') and s.slope_deg > self.max_climb_slope_deg) or mid_steep:
                    steep_rec = {
                        'index': idx,
                        'step_slope_deg': round(step_slope, 2),
                        'surface_slope_deg': round(max(s.slope_deg, mid_slope_deg), 2),
                        'dz': round(dz_step, 3),
                        'dh': round(dh, 3),
                        'source': source,
                        'midpoint': mid_steep,
                    }
                    steep_steps.append(steep_rec)
                    if reject_steep_climb:
                        raise ValueError(
                            f"unclimbable uphill slope at idx={idx}: step={steep_rec['step_slope_deg']}deg "
                            f"surface={steep_rec['surface_slope_deg']}deg > {self.max_climb_slope_deg}deg"
                        )

            counts[source] = counts.get(source, 0) + 1
            if swim_leg:
                counts['swim_legs'] += 1

            out_pt = {**orig_pt, 'x': s.x, 'y': s.y, 'z': target_z}
            out_points.append(out_pt)
            swim_segs.append(swim_leg)
            fall_segs.append(False)
            fall_zspeeds.append(0.0)
            fall_step_ms.append(50)
            states.append(state)
            sources.append(source)
            prev_xyz = [s.x, s.y, target_z]
            prev_in_water = (state == 'swim')

        door_blocks = (
            check_path_doors(
                origin,
                out_points,
                closed_doors,
                clearance_xy=door_clearance_xy,
                max_z_delta=door_max_z_delta,
            )
            if closed_doors is not None else []
        )
        for db in door_blocks:
            events.append({
                'index': db['index'],
                'kind': 'closed_door_blocked',
                'blockers': db['blockers'],
                'source': 'worldstate_gameobject',
            })
        if door_blocks and reject_closed_doors:
            first_block = door_blocks[0]
            guids = ','.join(str(b.get('guid') or '') for b in first_block['blockers'])
            raise ValueError(
                f"path blocked by closed door at idx={first_block['index']} (guids={guids})"
            )

        return SolvedTrajectory(
            points=out_points,
            swim_segments=swim_segs,
            states=states,
            sources=sources,
            fall_segments=fall_segs,
            fall_zspeeds=fall_zspeeds,
            fall_step_ms=fall_step_ms,
            events=events,
            steep_steps=steep_steps,
            door_blocks=door_blocks,
            end_fall_state=cur_fall,
            summary={
                'total_points': len(out_points),
                'map_snapped': counts['map'],
                'vmap_snapped': counts['vmap'],
                'water_surface': counts['water_surface'],
                'fallback_nav': counts['fallback_nav'],
                'wade_points': counts['wade'],
                'swim_legs': counts['swim_legs'],
                'fall_events': counts['fall_events'],
                'fall_points': counts['fall_points'],
                'steep_count': len(steep_steps),
                'door_blocked': bool(door_blocks),
                'door_block_count': len(door_blocks),
                'max_z_delta': round(max_z_delta, 4),
            },
        )


def gravity_enabled_by_env() -> bool:
    """Whether production loops enable Phase 2 gravity/falling (default ON; set AGENT_WOW_GRAVITY=0 to disable)."""
    return os.environ.get('AGENT_WOW_GRAVITY', '1').strip().lower() not in ('0', 'false', 'off', 'no')


def create_default_motion_solver(map_id: int, *, mmaps_dir: str | Path | None = None,
                                 maps_dir: str | Path | None = None,
                                 vmaps_dir: str | Path | None = None,
                                 race: int | None = None,
                                 gender: int = 0,
                                 display_id: int | None = None,
                                 native_display_id: int | None = None,
                                 scale: float = 1.0) -> MotionSolver | None:
    """Create a MotionSolver from env or standard AzerothCore data layout."""
    if os.environ.get('AGENT_WOW_SURFACE_SNAP', '1').strip().lower() in ('0', 'false', 'off', 'no'):
        return None
    base = Path(mmaps_dir).parent if mmaps_dir else None
    resolved_maps = Path(maps_dir) if maps_dir else (
        Path(os.environ['AGENT_WOW_MAPS']) if os.environ.get('AGENT_WOW_MAPS')
        else (base / 'maps' if base else None)
    )
    resolved_vmaps = Path(vmaps_dir) if vmaps_dir else (
        Path(os.environ['AGENT_WOW_VMAPS']) if os.environ.get('AGENT_WOW_VMAPS')
        else (base / 'vmaps' if base else None)
    )
    use_vmaps = os.environ.get('AGENT_WOW_USE_VMAPS', '1').strip().lower() not in ('0', 'false', 'off', 'no')
    provider = SurfaceProvider(
        map_id=map_id,
        maps_dir=resolved_maps if resolved_maps and resolved_maps.exists() else None,
        vmaps_dir=(resolved_vmaps if (use_vmaps and resolved_vmaps and resolved_vmaps.exists()) else None),
    )
    if provider.terrain is None and provider.vmap is None:
        return None
    if (race is not None or display_id is not None or native_display_id is not None
            or abs(float(scale) - 1.0) > 1e-4):
        prof = character_geometry_profile(
            race=race,
            gender=gender,
            display_id=display_id,
            native_display_id=native_display_id,
            scale=scale,
        )
        return MotionSolver(
            provider,
            swim_depth=prof['swim_depth'],
            swim_submersion=prof['swim_submersion'],
            eye_height=prof['eye_height'],
            collision_height=prof['collision_height'],
        )
    return MotionSolver(provider)


def extract_character_profile_from_state(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract race/gender/display_id/native_display_id/scale_x from decoded worldstate['self']."""
    if not isinstance(state, dict):
        return None
    me = state.get('self')
    if not isinstance(me, dict):
        return None
    race = me.get('race_id')
    if not race and me.get('bytes0'):
        race = int(me['bytes0']) & 0xFF
    gender = me.get('gender')
    if gender is None and me.get('bytes0'):
        gender = (int(me['bytes0']) >> 16) & 0xFF
    display_id = me.get('display_id') or None
    native_display_id = me.get('native_display_id') or None
    scale = me.get('scale_x', 1.0)
    if not (isinstance(scale, (int, float)) and math.isfinite(scale) and 0.1 <= float(scale) <= 10.0):
        scale = 1.0
    if not race and not display_id and not native_display_id and abs(float(scale) - 1.0) < 1e-4:
        return None
    return {
        'race': int(race) if race else None,
        'gender': int(gender) if gender is not None else 0,
        'display_id': int(display_id) if display_id else None,
        'native_display_id': int(native_display_id) if native_display_id else None,
        'scale': float(scale),
    }


def bind_character_profile_from_state(backend: Any, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Bind race/gender/displayId swim_depth & eye_height onto backend and its MotionSolver."""
    st = state if state is not None else getattr(backend, 'state', None)
    raw = extract_character_profile_from_state(st)
    if raw is None:
        return None
    prof = character_geometry_profile(**raw)
    solver = get_surface_solver(backend)
    if solver is not None and callable(getattr(solver, 'bind_character_profile', None)):
        prof = solver.bind_character_profile(**raw)
    backend.character_geometry = dict(prof)
    backend.swim_depth = float(prof['swim_depth'])
    backend.eye_height = float(prof['eye_height'])
    return prof


def check_line_of_sight(
    backend_or_solver: Any,
    start: tuple[float, float, float] | list[float],
    end: tuple[float, float, float] | list[float],
    *,
    target_height: float = 1.5,
    use_cache: bool = True,
    ignore_m2: bool = False,
) -> bool | None:
    """Safely query VMap LoS from a backend, MotionSolver, or SurfaceProvider.

    Returns True (clear), False (blocked), or None (VMap unavailable -> graceful degradation).
    """
    if backend_or_solver is None:
        return None
    if isinstance(backend_or_solver, (MotionSolver, SurfaceProvider)):
        return backend_or_solver.line_of_sight(
            start, end, target_height=target_height, use_cache=use_cache, ignore_m2=ignore_m2,
        )
    solver = get_surface_solver(backend_or_solver)
    if solver is None:
        return None
    fn = getattr(solver, 'line_of_sight', None)
    if not callable(fn):
        return None
    try:
        res = fn(start, end, target_height=target_height, use_cache=use_cache, ignore_m2=ignore_m2)
    except TypeError:
        try:
            res = fn(start, end, target_height=target_height, use_cache=use_cache)
        except TypeError:
            res = fn(start, end)
    if isinstance(res, bool):
        return res
    return None


def get_control_state(backend_or_state: Any) -> dict[str, Any]:
    """Read normalized self loss-of-control flags from a backend or decoded worldstate."""
    if isinstance(backend_or_state, dict):
        state = backend_or_state
        direct = None
    else:
        state = getattr(backend_or_state, 'state', None)
        direct = getattr(backend_or_state, 'control_state', None)
        if not isinstance(direct, dict):
            direct = None
    me = state.get('self') if isinstance(state, dict) else None
    ctrl = dict(me.get('control_state') or {}) if isinstance(me, dict) else {}
    if not ctrl and direct:
        ctrl = dict(direct)
    if isinstance(state, dict) and state.get('transfer_pending') is True:
        ctrl['transfer_pending'] = True
    elif not isinstance(backend_or_state, dict) and getattr(backend_or_state, 'transfer_pending', False) is True:
        ctrl['transfer_pending'] = True
    if isinstance(me, dict) and isinstance(me.get('active_cast'), dict):
        ctrl['active_cast'] = dict(me['active_cast'])
        ctrl['casting'] = True
    return ctrl


def movement_control_block_reason(
    backend_or_state: Any,
    *,
    now_monotonic_ms: float | None = None,
    block_while_casting: bool = True,
) -> str | None:
    """Return the active reason why client-initiated movement must pause, or None if free to move."""
    state = backend_or_state if isinstance(backend_or_state, dict) else getattr(backend_or_state,'state',None)
    if isinstance(state,dict) and state.get('transport_passenger'):
        return 'transport_passenger'
    ctrl = get_control_state(backend_or_state)
    if not ctrl:
        return None
    for key in (
        'transfer_pending',
        'stunned',
        'confused',
        'fleeing',
        'client_control_disabled',
        'rooted',
        'server_controlled',
        'disable_move',
        'taxi_flight',
    ):
        if ctrl.get(key) is True:
            return key
    if block_while_casting:
        ac = ctrl.get('active_cast')
        if isinstance(ac, dict) and int(ac.get('cast_time_ms') or 0) > 0:
            if now_monotonic_ms is None and not isinstance(backend_or_state, dict):
                fn = getattr(backend_or_state, 'stream_now', None)
                if callable(fn):
                    try:
                        val = fn()
                        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                            now_monotonic_ms = float(val)
                    except Exception:
                        pass
            if now_monotonic_ms is None:
                return 'casting'
            elapsed = float(now_monotonic_ms) - float(ac.get('started_monotonic_ms') or 0)
            if elapsed < float(ac['cast_time_ms']):
                return 'casting'
        elif ctrl.get('casting') is True:
            return 'casting'
    return None


def required_facing_angle(origin_xyz: list[float] | tuple[float, ...],
                          target_xyz: list[float] | tuple[float, ...]) -> float:
    """Compute WoW orientation [0, 2*pi) facing from origin to target."""
    return math.atan2(float(target_xyz[1]) - float(origin_xyz[1]),
                      float(target_xyz[0]) - float(origin_xyz[0])) % (2.0 * math.pi)


def is_within_facing_cone(
    origin_xyzo: list[float] | tuple[float, ...],
    target_xyz: list[float] | tuple[float, ...],
    *,
    half_angle_rad: float = math.pi / 2.0,
) -> bool:
    """Return True if target lies within +/-half_angle_rad of origin's facing (Spell.cpp:7102: +/-90 deg)."""
    dx = float(target_xyz[0]) - float(origin_xyzo[0])
    dy = float(target_xyz[1]) - float(origin_xyzo[1])
    if math.hypot(dx, dy) <= 1e-4:
        return True
    facing = float(origin_xyzo[3]) if len(origin_xyzo) >= 4 else 0.0
    want = math.atan2(dy, dx) % (2.0 * math.pi)
    diff = abs((want - facing + math.pi) % (2.0 * math.pi) - math.pi)
    return diff <= float(half_angle_rad) + 1e-6


def swim_safety_guard(
    backend: Any,
    points: list[dict[str, float]],
    swim_segments: list[bool] | None,
    *,
    origin: list[float] | tuple[float, float, float] | None = None,
    now_monotonic_ms: float | None = None,
    allow_hazard_swim_exit: bool = False,
    breath_warn_sec: float = 15.0,
    fatigue_warn_sec: float = 15.0,
) -> dict[str, Any]:
    """Guard underwater/deep-sea movement against breath drowning, fatigue, and lava hazards."""
    state = getattr(backend, 'state', None)
    if not isinstance(state, dict):
        return {'allow': True, 'need_surface_or_shore': False, 'reasons': [], 'safety': None}
    if now_monotonic_ms is None:
        fn = getattr(backend, 'stream_now', None)
        if callable(fn):
            try:
                val = fn()
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                    now_monotonic_ms = float(val)
            except Exception:
                pass
    from agent_wow_worldstate import mirror_timer_safety_status
    safety = mirror_timer_safety_status(
        state,
        now_monotonic_ms,
        breath_warn_sec=breath_warn_sec,
        fatigue_warn_sec=fatigue_warn_sec,
    )
    swims = list(swim_segments) if swim_segments else []
    if safety['safe'] or not swims or not any(swims) or allow_hazard_swim_exit:
        return {
            'allow': True,
            'need_surface_or_shore': bool(safety['need_surface_or_shore']),
            'reasons': list(safety['reasons']),
            'safety': safety,
        }
    start_z = float(origin[2]) if (origin is not None and len(origin) >= 3) else float(points[0]['z'])
    end_z = float(points[-1]['z'])
    min_z = min(float(p['z']) for p in points)
    exits_water = (len(swims) == len(points)) and (not swims[-1])
    if safety['must_surface']:
        # Refuse diving deeper while breath is low; allow surfacing or exiting water.
        if not exits_water and (end_z < start_z - 0.1 or min_z < start_z - 0.25):
            return {
                'allow': False,
                'need_surface_or_shore': True,
                'reasons': list(safety['reasons']),
                'safety': safety,
            }
    if safety['must_retreat_shore'] or safety['in_hazard_liquid']:
        # Refuse continuing purely in deep/hazard water without reaching dry land.
        if not exits_water and all(swims):
            return {
                'allow': False,
                'need_surface_or_shore': True,
                'reasons': list(safety['reasons']),
                'safety': safety,
            }
    return {
        'allow': True,
        'need_surface_or_shore': bool(safety['need_surface_or_shore']),
        'reasons': list(safety['reasons']),
        'safety': safety,
    }


def get_surface_solver(backend: Any) -> Any | None:
    """Return a real surface_solver attached to backend, ignoring bare auto-created Mock attributes."""
    solver = getattr(backend, 'surface_solver', None)
    if solver is None:
        return None
    if type(solver).__name__ in ('Mock', 'MagicMock', 'NonCallableMock', 'NonCallableMagicMock'):
        sp = getattr(solver, 'solve_path', None)
        if sp is None:
            return None
        has_cfg = (
            getattr(sp, 'side_effect', None) is not None
            or type(getattr(sp, 'return_value', None)).__name__ not in ('Mock', 'MagicMock', 'NonCallableMock', 'NonCallableMagicMock')
        )
        if not has_cfg:
            return None
    if not callable(getattr(solver, 'solve_path', None)):
        return None
    return solver


def _decode_speed_event_payload(payload_b64: str, *, has_extra_byte: bool = True) -> tuple[str | None, float | None]:
    try:
        data = base64.b64decode(payload_b64, validate=True)
        if not data:
            return None, None
        mask = data[0]
        off = 1
        guid = 0
        for i in range(8):
            if mask & (1 << i):
                if off >= len(data):
                    return None, None
                guid |= data[off] << (8 * i)
                off += 1
        extra = 1 if has_extra_byte else 0
        if off + 4 + extra + 4 > len(data):
            return None, None
        speed = struct.unpack_from('<f', data, off + 4 + extra)[0]
        if math.isfinite(speed) and 0.1 <= speed <= 30.0:
            return str(guid), float(speed)
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _is_valid_speed(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and 0.1 <= float(val) <= 30.0


def resolve_run_speed(backend: Any, default: float = 7.0) -> float:
    """Resolve live server-authoritative run speed from session or worldstate (never hardcoded 7.0)."""
    direct = getattr(backend, 'run_speed', None)
    if _is_valid_speed(direct):
        return float(direct)
    state = getattr(backend, 'state', None)
    if isinstance(state, dict):
        self_guid = str(getattr(backend, 'self_guid', '') or '')
        ev_log = state.get('event_log')
        if isinstance(ev_log, list):
            for ev in reversed(ev_log):
                if not isinstance(ev, dict) or ev.get('kind') != 'force_run_speed_change':
                    continue
                ev_guid = ev.get('guid')
                ev_speed = ev.get('speed')
                if ev_speed is None and ev.get('payload_base64'):
                    ev_guid, ev_speed = _decode_speed_event_payload(ev['payload_base64'], has_extra_byte=True)
                if _is_valid_speed(ev_speed) and (not self_guid or not ev_guid or str(ev_guid) == self_guid):
                    return float(ev_speed)
        me = state.get('self')
        if isinstance(me, dict):
            if _is_valid_speed(me.get('run_speed')):
                return float(me['run_speed'])
            speeds = (me.get('movement') or {}).get('speeds')
            if isinstance(speeds, (list, tuple)) and len(speeds) >= 2 and _is_valid_speed(speeds[1]):
                return float(speeds[1])
    return float(default)


def resolve_walk_speed(backend: Any, default: float = 2.5) -> float:
    """Resolve live server-authoritative walk speed from session or worldstate."""
    direct = getattr(backend, 'walk_speed', None)
    if _is_valid_speed(direct):
        return float(direct)
    state = getattr(backend, 'state', None)
    if isinstance(state, dict):
        self_guid = str(getattr(backend, 'self_guid', '') or '')
        ev_log = state.get('event_log')
        if isinstance(ev_log, list):
            for ev in reversed(ev_log):
                if not isinstance(ev, dict) or ev.get('opcode') != 0x2da:
                    continue
                ev_guid = ev.get('guid')
                ev_speed = ev.get('speed')
                if ev_speed is None and ev.get('payload_base64'):
                    ev_guid, ev_speed = _decode_speed_event_payload(ev['payload_base64'], has_extra_byte=False)
                if _is_valid_speed(ev_speed) and (not self_guid or not ev_guid or str(ev_guid) == self_guid):
                    return float(ev_speed)
        me = state.get('self')
        if isinstance(me, dict):
            if _is_valid_speed(me.get('walk_speed')):
                return float(me['walk_speed'])
            speeds = (me.get('movement') or {}).get('speeds')
            if isinstance(speeds, (list, tuple)) and len(speeds) >= 1 and _is_valid_speed(speeds[0]):
                return float(speeds[0])
    return float(default)


def resolve_move_speed(backend: Any, *, run: bool = True) -> float:
    """Resolve live horizontal speed matching Go bridge currentMoveSpeed(run, swim=false)."""
    return resolve_run_speed(backend) if run else resolve_walk_speed(backend)


def chunk_solved_path(
    points: list[dict[str, float]],
    *,
    origin: list[float] | tuple[float, float, float] | None = None,
    swim_flags: list[bool] | None = None,
    fall_flags: list[bool] | None = None,
    target_length: float = 30.0,
    max_points: int = 128,
    max_total_2d: float = 50.0,
    max_total_3d: float = 60.0,
    max_fall_points: int = 256,
    max_fall_total_2d: float = 80.0,
    max_fall_total_3d: float = 200.0,
) -> list[tuple[list[dict[str, float]], list[bool], list[bool], float, float]]:
    """Split a solved trajectory into bridge-legal chunks without cutting at airborne fall=True points.

    Each continuous fall/projectile arc plus its landing point (fall=False) stays in one
    chunk whenever it fits inside the bridge vertical cap (256 pts / 80 yd 2D / 200 yd 3D).
    Cuts are placed on grounded/landing points (before a fall begins or immediately after
    it lands); a mid-air split only occurs if a single uninterrupted fall run itself exceeds
    the hard bridge vertical cap (in which case the Go bridge persists pathFalling across RPCs).
    """
    n = len(points)
    if n == 0:
        return []
    swims = [bool(s) for s in swim_flags] if swim_flags is not None else [False] * n
    falls = [bool(f) for f in fall_flags] if fall_flags is not None else [False] * n

    if origin is not None and len(origin) >= 3:
        prev = [float(origin[0]), float(origin[1]), float(origin[2])]
    else:
        prev = [float(points[0]['x']), float(points[0]['y']), float(points[0]['z'])]

    d2d_list: list[float] = []
    d3d_list: list[float] = []
    for pt in points:
        xyz = [float(pt['x']), float(pt['y']), float(pt['z'])]
        d2d_list.append(math.hypot(xyz[0] - prev[0], xyz[1] - prev[1]))
        d3d_list.append(math.dist(prev, xyz))
        prev = xyz

    chunks: list[tuple[list[dict[str, float]], list[bool], list[bool], float, float]] = []
    chunk: list[dict[str, float]] = []
    chunk_swim: list[bool] = []
    chunk_fall: list[bool] = []
    len_2d = 0.0
    len_3d = 0.0
    chunk_has_fall = False

    def _valid_len(l2: float, l3: float, has_f: bool) -> float:
        return l3 if has_f else l2

    def _flush() -> None:
        nonlocal chunk, chunk_swim, chunk_fall, len_2d, len_3d, chunk_has_fall
        if chunk:
            chunks.append((chunk, chunk_swim, chunk_fall, len_2d, len_3d))
        chunk = []
        chunk_swim = []
        chunk_fall = []
        len_2d = 0.0
        len_3d = 0.0
        chunk_has_fall = False

    for idx in range(n):
        is_fall = falls[idx]
        d2 = d2d_list[idx]
        d3 = d3d_list[idx]
        currently_falling = bool(chunk and chunk_fall[-1])

        if is_fall and not currently_falling:
            # About to enter a fall run from grounded state: flush grounded prefix first if
            # keeping prefix + full fall run (up to landing) would exceed chunk budget/caps.
            if chunk and _valid_len(len_2d, len_3d, chunk_has_fall) >= 0.05:
                end_idx = idx
                while end_idx < n and falls[end_idx]:
                    end_idx += 1
                run_end = min(end_idx, n - 1)
                run_pts = run_end - idx + 1
                run_2d = sum(d2d_list[idx:run_end + 1])
                run_3d = sum(d3d_list[idx:run_end + 1])
                if (
                    len_3d + run_3d > target_length
                    or len(chunk) + run_pts > max_points
                    or len_2d + run_2d > max_total_2d
                    or len_3d + run_3d > max_total_3d
                ):
                    _flush()
        elif currently_falling:
            # Airborne: never cut on target_length; only split if hard bridge vertical cap exceeded.
            if (
                len(chunk) + 1 > max_fall_points
                or len_2d + d2 > max_fall_total_2d
                or len_3d + d3 > max_fall_total_3d
            ):
                _flush()
        else:
            # Grounded point following grounded state (or empty chunk).
            cap_pts = max_fall_points if chunk_has_fall else max_points
            cap_2d = max_fall_total_2d if chunk_has_fall else max_total_2d
            cap_3d = max_fall_total_3d if chunk_has_fall else max_total_3d
            if chunk and (
                len_3d + d3 > target_length
                or len(chunk) + 1 > cap_pts
                or len_2d + d2 > cap_2d
                or len_3d + d3 > cap_3d
            ) and _valid_len(len_2d, len_3d, chunk_has_fall) >= 0.05:
                _flush()

        chunk.append(points[idx])
        chunk_swim.append(swims[idx])
        chunk_fall.append(is_fall)
        len_2d += d2
        len_3d += d3
        if is_fall:
            chunk_has_fall = True

        # Right after appending a landing point (fall=False immediately following fall=True),
        # cut cleanly AT this landing point if the chunk already reached budget or ground caps.
        if currently_falling and not is_fall and idx + 1 < n:
            if (
                len_3d >= target_length
                or len(chunk) >= max_points
                or len_2d >= max_total_2d
                or len_3d >= max_total_3d
            ):
                _flush()

    if chunk:
        if chunks and _valid_len(len_2d, len_3d, chunk_has_fall) < 0.05:
            prev_c, prev_s, prev_f, prev_2d, prev_3d = chunks[-1]
            merged_has_fall = chunk_has_fall or any(prev_f)
            cap_pts = max_fall_points if merged_has_fall else max_points
            cap_2d = max_fall_total_2d if merged_has_fall else max_total_2d
            cap_3d = max_fall_total_3d if merged_has_fall else max_total_3d
            if (
                len(prev_c) + len(chunk) <= cap_pts
                and prev_2d + len_2d <= cap_2d
                and prev_3d + len_3d <= cap_3d
            ):
                chunks[-1] = (
                    prev_c + chunk,
                    prev_s + chunk_swim,
                    prev_f + chunk_fall,
                    prev_2d + len_2d,
                    prev_3d + len_3d,
                )
            else:
                chunks.append((chunk, chunk_swim, chunk_fall, len_2d, len_3d))
        else:
            chunks.append((chunk, chunk_swim, chunk_fall, len_2d, len_3d))

    return chunks


def send_solved_follow_path(
    backend: Any,
    points: list[dict[str, float]],
    *,
    run: bool = True,
    origin: list[float] | tuple[float, float, float] | None = None,
    target_length: float = 50.0,
    allow_swim: bool | None = None,
    enable_gravity: bool | None = None,
    run_speed: float | None = None,
    on_transport: bool | None = None,
    extra_params: dict[str, Any] | None = None,
    liquid: Any | None = None,
    dismount_before_swim_fn: Callable[[], dict[str, Any] | None] | None = None,
    drain_between_chunks_fn: Callable[[], Any] | None = None,
    on_subchunk_reply: Callable[[list[dict[str, float]], list[bool], list[bool], dict[str, Any]], None] | None = None,
    block_while_casting: bool = True,
    allow_hazard_swim_exit: bool = False,
    closed_doors: Any = None,
    reject_closed_doors: bool = False,
    door_clearance_xy: float = 2.5,
    door_max_z_delta: float = 3.5,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Unified surface/gravity/swim solver + safe re-chunking wrapper around bridge.follow_path.

    If `backend` has a real `surface_solver`, solves the path with live run speed and
    `gravity_enabled_by_env()`, safely re-chunks long falls/slides only at landing points
    (preserving cross-RPC fall_state), and dispatches each sub-chunk via `backend.rpc`.
    When `backend` has no `surface_solver`, falls back cleanly to a direct single RPC.
    """
    base_params = dict(extra_params or {})
    base_params.setdefault('run', bool(run))
    if not points:
        return backend.rpc('bridge.follow_path', {**base_params, 'points': points}), {
            'solved': False, 'had_fall': False, 'endpoint': None, 'points': [], 'summary': {}, 'subchunks': 0,
        }

    if origin is None:
        raw_origin = (
            getattr(backend, 'submitted_position', None)
            or getattr(backend, 'current_position', None)
            or getattr(backend, 'observed_position', None)
            or [points[0]['x'], points[0]['y'], points[0]['z']]
        )
        origin_xyz = [float(raw_origin[0]), float(raw_origin[1]), float(raw_origin[2])]
    else:
        origin_xyz = [float(origin[0]), float(origin[1]), float(origin[2])]

    # P1-5: Respect post-SMSG_NEW_WORLD settle window uniformly across all callers.
    settle_until = getattr(backend, '_map_change_settle_until', 0.0)
    if isinstance(settle_until, (int, float)) and not isinstance(settle_until, bool) and settle_until > 0.0:
        rem_settle = float(settle_until) - time.monotonic()
        if rem_settle > 0.0:
            time.sleep(min(rem_settle, 5.0))
        try:
            backend._map_change_settle_until = 0.0
        except Exception:
            pass

    # P1-3 / C-05 / C-08: Never emit client movement while stunned/confused/fleeing/rooted/transferring/casting.
    ctrl_block = movement_control_block_reason(backend, block_while_casting=block_while_casting)
    if ctrl_block is not None:
        return {
            'result': {'submittedPosition': list(origin_xyz), 'elapsedMs': 0, 'pausedByControl': ctrl_block},
        }, {
            'solved': False,
            'had_fall': False,
            'paused_by_control': ctrl_block,
            'endpoint': list(origin_xyz),
            'points': [],
            'summary': {'paused_by_control': ctrl_block},
            'subchunks': 0,
        }

    # G-08: Dynamic closed-door worldstate guard (opt-in via closed_doors / reject_closed_doors; zero VMap touch).
    eff_closed_doors = closed_doors if closed_doors is not None else (getattr(backend, 'state', None) if reject_closed_doors else None)
    if eff_closed_doors is not None and reject_closed_doors:
        pre_door_blocks = check_path_doors(
            origin_xyz,
            points,
            eff_closed_doors,
            clearance_xy=door_clearance_xy,
            max_z_delta=door_max_z_delta,
        )
        if pre_door_blocks:
            return {
                'error': 'closed_door_blocked',
                'door_blocks': pre_door_blocks,
            }, {
                'solved': False,
                'had_fall': False,
                'endpoint': list(origin_xyz),
                'points': list(points),
                'door_blocks': pre_door_blocks,
                'summary': {'door_blocked': True, 'door_block_count': len(pre_door_blocks)},
                'subchunks': 0,
            }

    # P1-5: Ensure surface_solver map_id matches current_map_id after any cross-map transfer.
    cur_map = getattr(backend, 'current_map_id', None)
    solver = get_surface_solver(backend)
    if (
        isinstance(cur_map, int)
        and solver is not None
        and hasattr(solver, 'surface')
        and getattr(solver.surface, 'map_id', cur_map) != cur_map
        and callable(getattr(backend, 'ensure_surface_solver_for_map', None))
    ):
        backend.ensure_surface_solver_for_map(cur_map)
        solver = get_surface_solver(backend)

    eff_allow_swim = bool(getattr(backend, 'allow_swim', False)) if allow_swim is None else bool(allow_swim)
    eff_gravity = gravity_enabled_by_env() if enable_gravity is None else bool(enable_gravity)
    eff_on_transport = bool(getattr(backend, 'on_transport', False)) if on_transport is None else bool(on_transport)
    eff_speed = resolve_move_speed(backend, run=bool(base_params['run'])) if run_speed is None else float(run_speed)

    if solver is None:
        call_params = {**base_params, 'points': points}
        if liquid is not None and eff_allow_swim:
            from agent_wow_liquid import swim_segments
            modes = swim_segments(origin_xyz, points, liquid.swim_at)
            if modes and any(modes):
                guard = swim_safety_guard(
                    backend, points, modes, origin=origin_xyz,
                    allow_hazard_swim_exit=allow_hazard_swim_exit,
                )
                if not guard['allow']:
                    return {
                        'error': 'mirror_timer_safety_abort',
                        'reasons': guard['reasons'],
                        'need_surface_or_shore': True,
                    }, {
                        'solved': False, 'had_fall': False, 'need_surface_or_shore': True,
                        'endpoint': list(origin_xyz), 'points': list(points),
                        'summary': {'mirror_timer_safety': guard['reasons']}, 'subchunks': 0,
                    }
                if dismount_before_swim_fn is not None:
                    ev = dismount_before_swim_fn()
                    if ev is not None and ev.get('status') not in ('dismounted', 'not_mounted'):
                        return {'error': 'swim_requires_dismount', 'detail': ev}, {
                            'solved': False, 'had_fall': False, 'endpoint': None, 'points': list(points), 'summary': {}, 'subchunks': 0,
                        }
                call_params['swimSegments'] = modes
        reply = backend.rpc('bridge.follow_path', call_params)
        end_pt = points[-1]
        return reply, {
            'solved': False,
            'had_fall': False,
            'endpoint': [float(end_pt['x']), float(end_pt['y']), float(end_pt['z'])],
            'points': list(points),
            'summary': {},
            'subchunks': 1,
        }

    solved = solver.solve_path(
        origin_xyz,
        points,
        allow_swim=eff_allow_swim,
        enable_gravity=eff_gravity,
        run_speed=eff_speed,
        fall_state=getattr(backend, 'fall_state', None),
        on_transport=eff_on_transport,
        closed_doors=eff_closed_doors,
        reject_closed_doors=reject_closed_doors,
        door_clearance_xy=door_clearance_xy,
        door_max_z_delta=door_max_z_delta,
    )
    backend.fall_state = solved.end_fall_state
    had_fall = bool((solved.fall_segments and any(solved.fall_segments)) or int(solved.summary.get('fall_events', 0)) > 0)
    solved_pts = solved.points
    solved_end = (
        [float(solved_pts[-1]['x']), float(solved_pts[-1]['y']), float(solved_pts[-1]['z'])]
        if solved_pts else list(origin_xyz)
    )
    if eff_allow_swim and solved_pts and any(solved.swim_segments):
        guard = swim_safety_guard(
            backend, solved_pts, solved.swim_segments, origin=origin_xyz,
            allow_hazard_swim_exit=allow_hazard_swim_exit,
        )
        if not guard['allow']:
            return {
                'error': 'mirror_timer_safety_abort',
                'reasons': guard['reasons'],
                'need_surface_or_shore': True,
            }, {
                'solved': True,
                'had_fall': had_fall,
                'need_surface_or_shore': True,
                'endpoint': list(origin_xyz),
                'points': solved_pts,
                'summary': {**dict(solved.summary), 'mirror_timer_safety': guard['reasons']},
                'subchunks': 0,
            }
    subchunks = chunk_solved_path(
        solved_pts,
        origin=origin_xyz,
        swim_flags=solved.swim_segments,
        fall_flags=solved.fall_segments,
        target_length=float(target_length),
    )

    last_reply: dict[str, Any] = {'result': {'submittedPosition': list(origin_xyz)}}
    dispatched = 0
    pt_offset = 0
    paused_reason: str | None = None
    for sc_idx, (sc_pts, sc_swim, sc_fall, sc_len2d, sc_len3d) in enumerate(subchunks):
        sc_cnt = len(sc_pts)
        sc_zspeeds = solved.fall_zspeeds[pt_offset:pt_offset + sc_cnt] if solved.fall_zspeeds else []
        sc_step_ms = solved.fall_step_ms[pt_offset:pt_offset + sc_cnt] if solved.fall_step_ms else []
        pt_offset += sc_cnt
        sc_has_fall = any(sc_fall)
        if (sc_len3d if sc_has_fall else sc_len2d) < 0.05 and len(subchunks) > 1:
            continue
        sc_params = {**base_params, 'points': sc_pts}
        if eff_allow_swim and any(sc_swim):
            if dismount_before_swim_fn is not None:
                ev = dismount_before_swim_fn()
                if ev is not None and ev.get('status') not in ('dismounted', 'not_mounted'):
                    return {'error': 'swim_requires_dismount', 'detail': ev}, {
                        'solved': True, 'had_fall': had_fall, 'endpoint': solved_end,
                        'points': solved_pts, 'summary': dict(solved.summary), 'subchunks': dispatched,
                    }
            sc_params['swimSegments'] = sc_swim
        if sc_has_fall:
            sc_params['fallSegments'] = sc_fall
            if len(sc_zspeeds) == sc_cnt:
                sc_params['fallZspeeds'] = sc_zspeeds
            if len(sc_step_ms) == sc_cnt:
                sc_params['fallStepMs'] = sc_step_ms
        reply = backend.rpc('bridge.follow_path', sc_params)
        last_reply = reply
        dispatched += 1
        if on_subchunk_reply is not None:
            on_subchunk_reply(sc_pts, sc_swim, sc_fall, reply)
        if 'error' in reply:
            break
        sub_pos = (reply.get('result') or {}).get('submittedPosition')
        if sub_pos is not None:
            sx, sy, sz = float(sub_pos[0]), float(sub_pos[1]), float(sub_pos[2])
            backend.submitted_position = [sx, sy, sz]
            end_pt = sc_pts[-1]
            if (
                math.hypot(sx - float(end_pt['x']), sy - float(end_pt['y'])) > 1.5
                or abs(sz - float(end_pt['z'])) > 1.5
            ):
                backend.fall_state = FallState(active=False)
                break
            if sc_idx + 1 < len(subchunks) and drain_between_chunks_fn is not None:
                drain_between_chunks_fn()
                paused_reason = movement_control_block_reason(backend, block_while_casting=block_while_casting)
                if paused_reason is not None:
                    break

    info = {
        'solved': True,
        'had_fall': had_fall,
        'endpoint': solved_end,
        'points': solved_pts,
        'states': list(solved.states),
        'swim_segments': list(solved.swim_segments),
        'fall_segments': list(solved.fall_segments),
        'door_blocks': list(solved.door_blocks),
        'summary': dict(solved.summary),
        'subchunks': dispatched,
    }
    if paused_reason is not None:
        info['paused_by_control'] = paused_reason
    return last_reply, info


def solved_water_z_bounds(
    solved_info: dict[str, Any] | None,
    *,
    index: int | None = None,
    total_points: int | None = None,
) -> tuple[float, float]:
    """Return allowed (min_dz, max_dz) for `(solved_z - raw_z)` on non-falling points.

    - Dry ground/vmap points stay strictly within `[-1.5, +1.5]` yd (single-floor
      anti-spoofing guard).
    - Shallow wading (`state == 'wade'` or `summary.wade_points > 0`) snaps DOWN
      from Detour's water-surface voxel Z to real `.map` riverbed `ground_z`, so
      it allows `[-4.0, +1.5]` yd (never permitting upward hover spoofing).
    - Deep swimming (`state == 'swim'`, `swim_segments`, or `water_surface`/`swim_legs`)
      allows `[-4.0, +4.0]` yd between water surface and swim submersion depth.
    """
    if not isinstance(solved_info, dict):
        return (-1.5, 1.5)
    summary = solved_info.get('summary') or {}
    swim_segs = solved_info.get('swim_segments') or ()
    states = solved_info.get('states')
    if isinstance(states, (list, tuple)) and states:
        if total_points is None or len(states) == total_points:
            idx = (len(states) - 1) if index is None else index
            if 0 <= idx < len(states):
                st = states[idx]
                is_swim = (st == 'swim') or (idx < len(swim_segs) and bool(swim_segs[idx]))
                if is_swim:
                    return (-4.0, 4.0)
                if st == 'wade':
                    return (-4.0, 1.5)
                return (-1.5, 1.5)
    has_swim = bool(
        any(swim_segs)
        or int(summary.get('water_surface') or 0) > 0
        or int(summary.get('swim_legs') or 0) > 0
    )
    if has_swim:
        return (-4.0, 4.0)
    if int(summary.get('wade_points') or 0) > 0:
        return (-4.0, 1.5)
    return (-1.5, 1.5)


def expected_solved_endpoint(raw_end: Any, solved_info: dict[str, Any] | None = None) -> list[float]:
    """Return expected landing XYZ for a chunk submitted via `send_solved_follow_path`.

    - Fall / projectile / sliding segments (`had_fall=True`): use solver's predicted
      landing XYZ (projectile inertia can legitimately land yards past `raw_end`).
    - Ground / vmap / wade / swim surface-snapped segments (`solved=True`, `had_fall=False`):
      Accept `solved_info['endpoint']` when XY stays locked to `raw_end` (<= 0.15 yd)
      and vertical snap is within `solved_water_z_bounds(solved_info)` (`[-1.5, +1.5]` yd
      on dry ground/vmap, `[-4.0, +1.5]` yd when wading onto riverbed, `[-4.0, +4.0]` yd
      when swimming).
    - Otherwise fall back strictly to `raw_end` so bogus XY drift or floor jumps fail.
    """
    if isinstance(raw_end, dict):
        raw = [float(raw_end['x']), float(raw_end['y']), float(raw_end['z'])]
    else:
        raw = [float(raw_end[0]), float(raw_end[1]), float(raw_end[2])]
    if isinstance(solved_info, dict):
        ep = solved_info.get('endpoint')
        if isinstance(ep, (list, tuple)) and len(ep) >= 3:
            ep3 = [float(ep[0]), float(ep[1]), float(ep[2])]
            if solved_info.get('had_fall'):
                return ep3
            min_dz, max_dz = solved_water_z_bounds(solved_info)
            dz = ep3[2] - raw[2]
            if (
                solved_info.get('solved')
                and math.hypot(ep3[0] - raw[0], ep3[1] - raw[1]) <= 0.15
                and min_dz <= dz <= max_dz
            ):
                return ep3
    return raw
