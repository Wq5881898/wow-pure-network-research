"""Offline builder, verifier & :8817 publisher for:
  Shimmering Flats Anchor -> Tanaris Road Pass -> Gadgetzan Anchor (5yd Detour relay)
  + Gadgetzan Anchor <-> Horde Flight Master 7824 Bulkrek Ragefist corridor.

Strictly offline-safe: never opens a game session or modifies game DB.
"""
from __future__ import annotations

import argparse
import heapq
import json
import math
from pathlib import Path
import sys
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from agent_wow_liquid import OutdoorLiquidMap
from agent_wow_route_guard import validate_route_polyline
from agent_wow_surface_plan import load_faction_table
from build_barrens_12_20_5yd_candidates import resample_path_5yd
from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
from leveling_ops import query_map_spawns

STAGE_ID = "40_thousand_needles_shimmering_flats_to_gadgetzan_relay"
STAGE_PATH = ROOT / f"data/stages/{STAGE_ID}.json"
ROUTE_PLANNER_BASE_URL = "http://100.116.145.92:8817"
MAPS_DIR = "/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps"

SHIMMERING_FLATS_ANCHOR = [-6218.44629, -3968.57983, -58.75008]
GADGETZAN_ANCHOR = [-7168.0, -3778.0, 8.46135]
GADGETZAN_HORDE_FM_STAND = [-7048.0, -3779.4, 10.28]  # 2.8yd from 7824 Bulkrek Ragefist
ALLIANCE_FM_7823 = [-7224.87, -3738.21, 8.48369]

# Explicit canyon road centerline from Shimmering Flats -> Tanaris pass -> Gadgetzan North Gate
EXPLICIT_VIA = [
    [-6232.0, -3958.0, -58.75],
    [-6340.0, -3890.0, -58.7],
    [-6480.0, -3790.0, -58.7],
    [-6600.0, -3710.0, -58.7],
    [-6660.0, -3700.0, -58.8],
    [-6680.0, -3700.0, -56.8],
    [-6700.0, -3700.0, -47.9],
    [-6720.0, -3700.0, -37.8],
    [-6740.0, -3700.0, -27.4],
    [-6760.0, -3700.0, -19.1],
    [-6778.0, -3712.0, -9.6],
    [-6780.0, -3735.0, -0.5],
    [-6800.0, -3740.0, 8.2],
    [-6820.0, -3750.0, 20.0],
    [-6840.0, -3760.0, 30.2],
    [-6860.0, -3750.0, 38.9],
    [-6880.0, -3770.0, 48.8],
    [-6900.0, -3770.0, 55.6],
    [-6920.0, -3740.0, 55.7],
    [-6935.0, -3710.0, 49.0],
    [-6950.0, -3710.0, 42.0],
    [-6965.0, -3710.0, 36.7],
    [-6980.0, -3720.0, 32.2],
    [-6995.0, -3700.0, 26.3],
    [-7010.0, -3680.0, 20.7],
    [-7025.0, -3670.0, 17.3],
    [-7055.0, -3670.0, 14.36728],
    [-7080.0, -3755.0, 9.01602],
]


def find_gentle_via_points(lm, spawns, factions, player_level=40):
    """Find a low-slope, hostile-avoiding road corridor across the Shimmering Flats -> Tanaris pass."""
    step = 8
    zc = {}

    def getz(x, y):
        key = (x, y)
        if key not in zc:
            t = lm.terrain_sample(x, y)
            if t is None or float(t.get("water_depth") or 0.0) > 0.4:
                zc[key] = None
            else:
                zc[key] = float(t["ground_z"])
        return zc[key]

    # Pre-filter hostile creatures in corridor bounding box
    hostiles = []
    for s in spawns:
        x, y = float(s["x"]), float(s["y"])
        if not (-7350 <= x <= -6150 and -4700 <= y <= -3000):
            continue
        f = factions.get(s["faction"])
        is_hostile = bool(f and s.get("type") != 8 and (f[5] & 5 or 2 in f[6:10]))
        if not is_hostile:
            continue
        gate = max(5, min(45, 18 + int(s["max"]) - int(player_level))) + 5 + float(s.get("wander", 0))
        if s.get("rank") or int(s["max"]) > int(player_level):
            gate = max(gate, 38.0)
        hostiles.append((x, y, gate, int(s["entry"])))

    # Add explicit huge exclusion around Alliance flightmaster 7823
    hostiles.append((ALLIANCE_FM_7823[0], ALLIANCE_FM_7823[1], 65.0, 7823))

    def hazard_penalty(x, y):
        pen = 0.0
        for hx, hy, gate, entry in hostiles:
            if abs(x - hx) > gate + 12 or abs(y - hy) > gate + 12:
                continue
            d = math.hypot(x - hx, y - hy)
            if d < gate:
                pen += 5000.0 + (gate - d) * 200.0
            elif d < gate + 10.0:
                pen += (gate + 10.0 - d) * 15.0
        return pen

    sx = round(SHIMMERING_FLATS_ANCHOR[0] / step) * step
    sy = round(SHIMMERING_FLATS_ANCHOR[1] / step) * step
    gx = round(GADGETZAN_ANCHOR[0] / step) * step
    gy = round(GADGETZAN_ANCHOR[1] / step) * step

    pq = [(0.0, sx, sy)]
    dist = {(sx, sy): 0.0}
    prev = {}
    found = None
    dirs = [
        (-step, 0), (step, 0), (0, -step), (0, step),
        (-step, -step), (-step, step), (step, -step), (step, step),
    ]

    while pq:
        d, x, y = heapq.heappop(pq)
        if d > dist.get((x, y), 1e18):
            continue
        if abs(x - gx) <= step and abs(y - gy) <= step:
            found = (x, y)
            break
        z0 = getz(x, y)
        if z0 is None:
            continue
        for dx, dy in dirs:
            nx, ny = x + dx, y + dy
            if not (-7320 <= nx <= -6160 and -4650 <= ny <= -3050):
                continue
            z1 = getz(nx, ny)
            if z1 is None:
                continue
            h = math.hypot(dx, dy)
            sl = abs(z1 - z0) / h
            if sl > 0.52:  # ~27.5 deg max grid slope
                continue
            hp = hazard_penalty(nx, ny)
            nd = d + h * (1.0 + 6.0 * sl * sl) + hp
            if nd < dist.get((nx, ny), 1e18):
                dist[(nx, ny)] = nd
                prev[(nx, ny)] = (x, y)
                heapq.heappush(pq, (nd, nx, ny))

    if found is None:
        raise RuntimeError("No gentle terrain path found between Shimmering Flats and Gadgetzan")

    raw = []
    cur = found
    while cur in prev:
        raw.append([float(cur[0]), float(cur[1]), round(getz(cur[0], cur[1]), 4)])
        cur = prev[cur]
    raw.append([float(sx), float(sy), round(getz(sx, sy), 4)])
    raw.reverse()

    # Subsample every 3 grid steps (~24 yd) as Detour via points
    via = [raw[i] for i in range(2, len(raw) - 2, 3)]
    return via


def make_patrol_draft_v1(source_map: str, points: list[list[float]]) -> dict:
    waypoints = [{"xyz": [round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3)]} for p in points]
    edges = [[i, i + 1] for i in range(len(waypoints) - 1)]
    return {
        "schema": "patrol-draft/v1",
        "source": source_map,
        "loop": False,
        "waypoints": waypoints,
        "edges": edges,
    }


def publish_to_8817(map_key: str, name: str, draft: dict, *, overwrite: bool = False) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    post_url = f"{ROUTE_PLANNER_BASE_URL}/route-library?{map_key}"
    body = json.dumps({"action": "save", "name": name, "data": draft, "overwrite": bool(overwrite)}).encode("utf-8")
    req = urllib.request.Request(post_url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener.open(req, timeout=15) as resp:
            post_status = resp.status
            post_body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        post_status = err.code
        post_body = err.read().decode("utf-8", errors="replace")
        if post_status != 409:
            raise RuntimeError(f":8817 POST {map_key}/{name} failed HTTP {post_status}: {post_body}")

    items = json.loads(opener.open(post_url, timeout=15).read().decode("utf-8"))
    found = next((x for x in items if x.get("name") == name), None)
    match = bool(found and found.get("data") == draft)
    return {
        "map_key": map_key,
        "name": name,
        "post_status": post_status,
        "match": match,
        "waypoints": len(draft["waypoints"]),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()

    lm = OutdoorLiquidMap(MAPS_DIR, 1)
    spawns = query_map_spawns(1)
    factions = load_faction_table()

    via = EXPLICIT_VIA
    with ResidentNav(1) as nav:
        dense_out = nav.chain(SHIMMERING_FLATS_ANCHOR, via + [GADGETZAN_ANCHOR])
        p5_out = resample_path_5yd(dense_out)
        p5_out[0] = list(SHIMMERING_FLATS_ANCHOR)
        p5_out[-1] = list(GADGETZAN_ANCHOR)
        p5_back = list(reversed(p5_out))

        dense_fm = nav.safe_hop(GADGETZAN_ANCHOR, GADGETZAN_HORDE_FM_STAND)
        p5_to_fm = resample_path_5yd(dense_fm)
        p5_to_fm[0] = list(GADGETZAN_ANCHOR)
        p5_from_fm = list(reversed(p5_to_fm))

    m_out = audit_corridor(p5_out, spawns, factions, player_level=40)
    m_dense = audit_corridor(dense_out, spawns, factions, player_level=40)
    m_fm = audit_corridor(p5_to_fm, spawns, factions, player_level=40)
    chk_out = validate_route_polyline(p5_out, max_slope_deg=48.0, max_z_step_yd=2.5, loop=False)
    chk_back = validate_route_polyline(p5_back, max_slope_deg=48.0, max_z_step_yd=2.5, loop=False)
    chk_fm = validate_route_polyline(p5_to_fm, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)

    min_7823_out = round(min(math.dist(p[:3], ALLIANCE_FM_7823) for p in p5_out), 2)
    min_7823_fm = round(min(math.dist(p[:3], ALLIANCE_FM_7823) for p in p5_to_fm), 2)
    max_water = max(
        float((lm.terrain_sample(p[0], p[1]) or {}).get("water_depth") or 0.0)
        for p in p5_out + p5_to_fm
    )

    length_yd = round(sum(math.dist(a[:3], b[:3]) for a, b in zip(p5_out, p5_out[1:])), 2)
    fm_length_yd = round(sum(math.dist(a[:3], b[:3]) for a, b in zip(p5_to_fm, p5_to_fm[1:])), 2)

    xs = [p[0] for p in p5_out]
    ys = [p[1] for p in p5_out]
    bounds = [math.floor(min(xs) - 10), math.ceil(max(xs) + 10), math.floor(min(ys) - 10), math.ceil(max(ys) + 10)]

    spec = {
        "stage_id": STAGE_ID,
        "profile": "AzerothCore 3.3.5a / Horde Orc Warrior",
        "area": "Thousand Needles Shimmering Flats -> Tanaris Gadgetzan Anchor 5yd Detour relay",
        "character_profile": {"race": 2, "class_id": 1},
        "map": 1,
        "bounds": bounds,
        "login_anchor": list(SHIMMERING_FLATS_ANCHOR),
        "out_via": via,
        "goal": list(GADGETZAN_ANCHOR),
        "back_via": list(reversed(via)),
        "refuge": list(SHIMMERING_FLATS_ANCHOR),
        "patrol": [],
        "entries": [],
        "level_band": [35, 43],
        "start_level": 40,
        "stop_level": 45,
        "entry_wait_seconds": 15,
        "require_static_corridor_clear": m_out["hostile_blockers"] == 0,
        "survey_only": True,
        "settle_at_survey_goal": True,
        "world_rows_file": "data/world_creatures_map1.json",
        "min_start_health": 1100,
        "min_durability_ratio": 0.3,
        "corridor_mount_enabled": True,
        "mount_spell_id": 23252,
        "gadgetzan_flightmaster": {
            "entry": 7824,
            "name": "Bulkrek Ragefist",
            "taxi_node_id": 40,
            "stand_point": p5_to_fm[-1],
            "to_flightmaster": p5_to_fm,
            "from_flightmaster": p5_from_fm,
        },
        "hazard_avoidance": {
            "player_level_audited": 40,
            "hostile_blockers_5yd": m_out["hostile_blockers"],
            "hostile_blockers_dense": m_dense["hostile_blockers"],
            "strict_hostile_violations": m_out["strict_hostile_violations"],
            "min_hostile_margin_yd": m_out["min_hostile_margin_yd"],
            "min_dist_7823_out_yd": min_7823_out,
            "min_dist_7823_fm_yd": min_7823_fm,
        },
        "base": {
            "route_id": STAGE_ID,
            "login_anchor": list(SHIMMERING_FLATS_ANCHOR),
            "goal": list(GADGETZAN_ANCHOR),
            "out": p5_out,
            "back": p5_back,
        },
    }

    if args.write:
        if not chk_out["ok"] or not chk_back["ok"] or not chk_fm["ok"]:
            raise RuntimeError(f"polyline check failed: out={chk_out}, fm={chk_fm}")
        STAGE_PATH.write_text(json.dumps(spec, separators=(",", ":")) + "\n", encoding="utf-8")

    pub = None
    if args.publish:
        draft = make_patrol_draft_v1("tanaris", p5_out)
        pub = publish_to_8817("tanaris", STAGE_ID, draft, overwrite=args.overwrite)
        if not pub["match"]:
            raise RuntimeError(f":8817 publish verify failed: {pub}")

    print(json.dumps({
        "stage_id": STAGE_ID,
        "via_count": len(via),
        "waypoints_5yd": len(p5_out),
        "length_yd": length_yd,
        "fm_waypoints_5yd": len(p5_to_fm),
        "fm_length_yd": fm_length_yd,
        "fm_end": p5_to_fm[-1],
        "max_5yd_slope_dense": round(max_5yd_slope(dense_out), 3),
        "chk_out": chk_out,
        "chk_fm": chk_fm,
        "max_water_yd": round(max_water, 3),
        "min_dist_7823_out_yd": min_7823_out,
        "min_dist_7823_fm_yd": min_7823_fm,
        "audit_out": m_out,
        "audit_fm": m_fm,
        "published_8817": pub,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
