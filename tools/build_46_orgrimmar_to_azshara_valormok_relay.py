"""Offline builder, verifier & :8817 publisher for:
  Orgrimmar Inn [1633.99, -4438.4, 15.9626]
  -> Orgrimmar West Gate -> Southfury Bridge -> East Ashenvale -> Azshara Entrance
  -> Azshara Valormok Anchor [3598.0, -4395.0, 115.33008]
  + Valormok Anchor <-> Flight Master 8610 Kroum [3664.02, -4390.45, 113.169].

Uses AGENT_WOW_RESIDENT_NAV=/nonexistent -> OfflineSurfaceNav (.cache/region_nav_review_candidate).
Strictly offline-safe: never opens a game session or modifies game DB.
"""
from __future__ import annotations

import argparse
import heapq
import json
import math
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from agent_wow_liquid import OutdoorLiquidMap
from agent_wow_route_guard import validate_route_polyline
from agent_wow_surface_plan import OfflineSurfaceNav, load_faction_table, path as surface_path
from build_barrens_12_20_5yd_candidates import resample_path_5yd
from build_relay_auto import audit_corridor, max_5yd_slope
from leveling_ops import query_map_spawns

STAGE_ID = "46_orgrimmar_inn_to_azshara_valormok_relay"
STAGE_PATH = ROOT / f"data/stages/{STAGE_ID}.json"
ROUTE_PLANNER_BASE_URL = "http://100.116.145.92:8817"
MAPS_DIR = "/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps"

ORG_INN = [1633.98999, -4438.3999, 15.96256]
VALORMOK_ANCHOR = [3598.0, -4395.0, 115.33008]
VALORMOK_FM_POS = [3664.02, -4390.45, 113.169]
VALORMOK_FM_STAND = [3662.0, -4390.5, 113.2]

# Orgrimmar West Gate -> Southfury River Bridge (WMO bridge deck, verified via acore_world Grunt coords)
ORG_WEST_WAYPOINTS = [
    [1570.0, -4200.0, 42.0],     # Valley of Wisdom / West Exit approach
    [1631.0, -4118.0, 31.3],     # West Tunnel entrance (Grunts at 1632, -4117)
    [1690.0, -4098.0, 39.0],     # Mid tunnel (Grunts at 1682, -4100)
    [1698.0, -3912.0, 51.9],     # West Gate outer archway (Grunts at 1698, -3903)
    [1645.0, -3843.0, 51.5],     # West Gate exit road
    [1637.0, -3828.0, 50.7],     # West Gate outer Grunts (1637.6, -3829.6, 50.7)
    [2050.0, -3555.0, 76.0],     # East Ashenvale road (past Southfury River bridge)
]


def safe_hop_offline(nav: OfflineSurfaceNav, a: list[float], b: list[float], depth: int = 0, max_depth: int = 2, lm: OutdoorLiquidMap | None = None) -> list[list[float]]:
    try:
        return surface_path(a, b, map_id=1, nav=nav)
    except Exception as exc:
        if depth >= max_depth:
            raise
        mx, my, mz = (a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0, (a[2] + b[2]) / 2.0
        dx, dy = b[0] - a[0], b[1] - a[1]
        span = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / span, dx / span
        for offset in (0.0, 8.0, -8.0, 18.0, -18.0):
            try:
                px, py = mx + nx * offset, my + ny * offset
                pz = mz
                if lm is not None:
                    ts = lm.terrain_sample(px, py)
                    if ts and ts.get("ground_z") is not None:
                        pz = float(ts["ground_z"])
                mid = [px, py, pz]
                p1 = safe_hop_offline(nav, a, mid, depth + 1, max_depth, lm=lm)
                p2 = safe_hop_offline(nav, p1[-1], b, depth + 1, max_depth, lm=lm)
                return p1 + p2[1:]
            except Exception:
                continue
        raise exc


def dedup_xy_seams(pts: list[list[float]], min_xy: float = 0.05) -> list[list[float]]:
    out: list[list[float]] = []
    for p in pts:
        if out and math.dist(out[-1][:2], p[:2]) < min_xy:
            continue
        out.append([float(p[0]), float(p[1]), float(p[2])])
    if pts and out and math.dist(out[-1][:3], pts[-1][:3]) > 1e-4:
        if math.dist(out[-1][:2], pts[-1][:2]) < min_xy:
            out[-1] = [float(pts[-1][0]), float(pts[-1][1]), float(pts[-1][2])]
        else:
            out.append([float(pts[-1][0]), float(pts[-1][1]), float(pts[-1][2])])
    return out


def chain_offline(nav: OfflineSurfaceNav, start: list[float], targets: list[list[float]], label: str = "chain", lm: OutdoorLiquidMap | None = None) -> list[list[float]]:
    out = [list(start)]
    cur = list(start)
    for idx, t in enumerate(targets, 1):
        print(f"[{label}] hop {idx}/{len(targets)} {cur[:2]} -> {t[:2]}", file=sys.stderr, flush=True)
        leg = dedup_xy_seams(safe_hop_offline(nav, cur, list(t), lm=lm))
        out.extend(leg[1:])
        cur = leg[-1]
    return dedup_xy_seams(out)


def find_gentle_ashenvale_to_valormok_via(
    lm: OutdoorLiquidMap,
    spawns: list[dict],
    factions: dict,
    start_xyz: list[float],
    goal_xyz: list[float],
    player_level: int = 46,
    stride: int = 12,
) -> list[list[float]]:
    """Dijkstra on 12yd terrain grid avoiding water, steep cliffs, Alliance, and hostile aggro."""
    step = 12
    zc: dict[tuple[int, int], float | None] = {}

    def getz(x: int, y: int) -> float | None:
        key = (x, y)
        if key not in zc:
            t = lm.terrain_sample(x, y)
            if t is None or float(t.get("water_depth") or 0.0) > 0.25 or float(t.get("slope_deg") or 0.0) > 46.0:
                zc[key] = None
            else:
                zc[key] = float(t["ground_z"])
        return zc[key]

    hostiles = []
    for s in spawns:
        x, y = float(s["x"]), float(s["y"])
        if not (1500 <= x <= 3800 and -4700 <= y <= -2400):
            continue
        f = factions.get(s["faction"])
        is_hostile = bool(f and s.get("type") != 8 and (f[5] & 5 or 2 in f[6:10]))
        if not is_hostile:
            continue
        gate = max(14.0, min(48.0, 18.0 + int(s["max"]) - int(player_level))) + 14.0 + float(s.get("wander", 0))
        if s.get("rank") or int(s["max"]) > int(player_level):
            gate = max(gate, 52.0)
        # Extra wide berth for Alliance guards/NPCs (faction 79/80/etc. or level >= 50)
        if int(s["max"]) >= 50:
            gate = max(gate, 70.0)
        hostiles.append((x, y, gate, int(s["entry"])))

    def hazard_penalty(x: int, y: int) -> float:
        pen = 0.0
        for hx, hy, gate, _ in hostiles:
            if abs(x - hx) > gate + 16 or abs(y - hy) > gate + 16:
                continue
            d = math.hypot(x - hx, y - hy)
            if d < gate:
                pen += 8000.0 + (gate - d) * 300.0
            elif d < gate + 14.0:
                pen += (gate + 14.0 - d) * 20.0
        return pen

    sx = round(start_xyz[0] / step) * step
    sy = round(start_xyz[1] / step) * step
    gx = round(goal_xyz[0] / step) * step
    gy = round(goal_xyz[1] / step) * step

    # Ensure start cell is valid
    if getz(sx, sy) is None:
        for r in range(1, 6):
            found_s = False
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    if getz(sx + dx * step, sy + dy * step) is not None:
                        sx, sy = sx + dx * step, sy + dy * step
                        found_s = True
                        break
                if found_s:
                    break
            if found_s:
                break

    pq = [(0.0, sx, sy)]
    dist = {(sx, sy): 0.0}
    prev: dict[tuple[int, int], tuple[int, int]] = {}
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
            if not (1550 <= nx <= 3750 and -4650 <= ny <= -2500):
                continue
            z1 = getz(nx, ny)
            if z1 is None:
                continue
            h = math.hypot(dx, dy)
            sl = abs(z1 - z0) / h
            if sl > 0.65:
                continue
            hp = hazard_penalty(nx, ny)
            nd = d + h * (1.0 + 14.0 * sl * sl) + hp
            if nd < dist.get((nx, ny), 1e18):
                dist[(nx, ny)] = nd
                prev[(nx, ny)] = (x, y)
                heapq.heappush(pq, (nd, nx, ny))

    if found is None:
        raise RuntimeError("No gentle terrain path found from bridge to Valormok")

    raw = []
    cur = found
    while cur in prev:
        raw.append([float(cur[0]), float(cur[1]), round(float(getz(cur[0], cur[1])), 3)])
        cur = prev[cur]
    raw.append([float(sx), float(sy), round(float(getz(sx, sy)), 3)])
    raw.reverse()

    via = [raw[i] for i in range(max(2, stride // 2), max(2, len(raw) - stride // 2), stride)]
    return via


def make_patrol_draft_v1(source_map: str, points: list[list[float]]) -> dict:
    waypoints = [
        {"xyz": [round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3)]}
        for p in points
    ]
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
    body = json.dumps({
        "action": "save",
        "name": name,
        "data": draft,
        "overwrite": bool(overwrite),
    }).encode("utf-8")
    req = urllib.request.Request(
        post_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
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

    os.environ["AGENT_WOW_RESIDENT_NAV"] = "/nonexistent"
    lm = OutdoorLiquidMap(MAPS_DIR, 1)
    spawns = query_map_spawns(1)
    factions = load_faction_table()
    nav = OfflineSurfaceNav(map_id=1)

    # Part 1: Orgrimmar Inn -> West Gate -> East Ashenvale ([2050, -3555, 76.0])
    org_to_ashenvale = chain_offline(nav, ORG_INN, ORG_WEST_WAYPOINTS, label="org_west")
    ash_start = list(org_to_ashenvale[-1])

    # Part 2: East Ashenvale -> Ashenvale-Azshara Bridge West Approach ([2850.0, -3550.0, 118.5])
    # Verified Warsong road anchors (7/7 hops PASS)
    bridge_west = [2850.0, -3550.0, 118.5]
    bridge_east = [2860.0, -3935.4, 104.9]
    via_ash = [
        [x, y, round(float(lm.terrain_sample(x, y)["ground_z"]), 3)]
        for x, y in (
            (2040.0, -3504.0),
            (2124.0, -3444.0),
            (2268.0, -3396.0),
            (2412.0, -3384.0),
            (2556.0, -3420.0),
            (2700.0, -3456.0),
        )
    ]
    ash_to_bridge = chain_offline(nav, ash_start, via_ash + [bridge_west], label="ashenvale", lm=lm)

    # Part 3: Ashenvale-Azshara Road Bridge ([2850, -3550, 118.5] -> [2860.0, -3935.4, 104.9])
    print(f"[bridge] crossing {ash_to_bridge[-1]} -> {bridge_east}", file=sys.stderr, flush=True)
    bridge_cross = safe_hop_offline(nav, ash_to_bridge[-1], bridge_east, lm=lm)
    az_start = list(bridge_cross[-1])

    # Part 4: Azshara Flat Main Road -> Valormok Anchor ([3598.0, -4395.0, 115.33008])
    print(f"[dijkstra-az] planning from {az_start} to {VALORMOK_ANCHOR}", file=sys.stderr, flush=True)
    via_az = find_gentle_ashenvale_to_valormok_via(lm, spawns, factions, az_start, VALORMOK_ANCHOR, player_level=46, stride=6)
    print(f"[dijkstra-az] found {len(via_az)} anchors", file=sys.stderr, flush=True)
    az_to_valormok = chain_offline(nav, az_start, via_az + [VALORMOK_ANCHOR], label="azshara", lm=lm)

    bridge_to_valormok = ash_to_bridge + bridge_cross[1:] + az_to_valormok[1:]
    org_to_bridge = org_to_ashenvale
    bridge_end = ash_start
    via_wild = via_ash + [bridge_west, bridge_east] + via_az

    dense_out = org_to_ashenvale + bridge_to_valormok[1:]
    # Per-part slope breakdown
    part_guards = {}
    for pname, ppts in (
        ("org_west", org_to_ashenvale),
        ("ashenvale", ash_to_bridge),
        ("bridge", bridge_cross),
        ("azshara", az_to_valormok),
    ):
        g = validate_route_polyline(ppts, max_slope_deg=45.0, max_z_step_yd=2.5, loop=False)
        part_guards[pname] = {
            "ok": g["ok"],
            "max_slope_deg": g["max_slope_deg_observed"],
            "max_z_step": g["max_z_step_yd_observed"],
            "n_slope_viol": len(g["slope_violations"]),
            "sample_slope_viol": g["slope_violations"][:3],
        }
    p5_out = resample_path_5yd(dense_out)
    p5_out[0] = list(ORG_INN)
    p5_out[-1] = list(VALORMOK_ANCHOR)

    # Part 3: Valormok Anchor <-> 8610 Kroum (Flight Master)
    dense_fm = safe_hop_offline(nav, VALORMOK_ANCHOR, VALORMOK_FM_STAND)
    p5_to_fm = resample_path_5yd(dense_fm)
    p5_to_fm[0] = list(VALORMOK_ANCHOR)
    p5_from_fm = list(reversed(p5_to_fm))

    # Audits
    m_out = audit_corridor(p5_out, spawns, factions, player_level=46)
    m_wild = audit_corridor(resample_path_5yd(bridge_to_valormok), spawns, factions, player_level=46)
    m_fm = audit_corridor(p5_to_fm, spawns, factions, player_level=46)
    chk_wild = validate_route_polyline(bridge_to_valormok, max_slope_deg=45.0, max_z_step_yd=2.5, loop=False)
    chk_p5 = validate_route_polyline(p5_out, max_slope_deg=48.0, max_z_step_yd=2.5, loop=False)
    chk_fm = validate_route_polyline(p5_to_fm, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)

    # Water check on FULL path using actual Detour Z vs liquid_z (correctly handles bridges above water!)
    wild_water_points = []
    for p in dense_out:
        t = lm.terrain_sample(p[0], p[1])
        if t and t.get("liquid_z") is not None:
            submerged = float(t["liquid_z"]) - float(p[2])
            if submerged > 0.05:
                wild_water_points.append((round(p[0], 1), round(p[1], 1), round(p[2], 1), round(float(t["liquid_z"]), 1), round(submerged, 2)))

    summary = {
        "stage_id": STAGE_ID,
        "org_to_bridge_yd": round(sum(math.dist(a, b) for a, b in zip(org_to_bridge, org_to_bridge[1:])), 1),
        "bridge_end": bridge_end,
        "via_wild_count": len(via_wild),
        "bridge_to_valormok_yd": round(sum(math.dist(a, b) for a, b in zip(bridge_to_valormok, bridge_to_valormok[1:])), 1),
        "dense_pts": len(dense_out),
        "p5_pts": len(p5_out),
        "p5_yd": m_out["length_yd"],
        "max_5yd_slope_p5": round(max_5yd_slope(p5_out), 3),
        "wild_guard_ok": chk_wild["ok"],
        "wild_max_slope_deg": chk_wild["max_slope_deg_observed"],
        "wild_max_z_step": chk_wild["max_z_step_yd_observed"],
        "p5_guard_ok": chk_p5["ok"],
        "p5_max_slope_deg": chk_p5["max_slope_deg_observed"],
        "p5_max_z_step": chk_p5["max_z_step_yd_observed"],
        "fm_guard_ok": chk_fm["ok"],
        "fm_yd": m_fm["length_yd"],
        "fm_dist_to_kroum": round(math.dist(p5_to_fm[-1], VALORMOK_FM_POS), 2),
        "hostile_blockers_out": m_out["hostile_blockers"],
        "strict_hostile_violations_out": m_out["strict_hostile_violations"][:10],
        "min_hostile_margin_out": m_out["min_hostile_margin_yd"],
        "wild_water_hits": len(wild_water_points),
        "wild_water_sample": wild_water_points[:5],
        "part_guards": part_guards,
    }

    if args.write:
        xs = [p[0] for p in p5_out + p5_to_fm]
        ys = [p[1] for p in p5_out + p5_to_fm]
        spec = {
            "stage_id": STAGE_ID,
            "profile": "AzerothCore 3.3.5a / Horde Orc Warrior",
            "area": "Orgrimmar Inn -> West Gate -> East Ashenvale -> Azshara Valormok Relay (Lv 46)",
            "map": 1,
            "bounds": [int(min(xs)) - 30, int(max(xs)) + 30, int(min(ys)) - 30, int(max(ys)) + 30],
            "login_anchor": ORG_INN,
            "goal": VALORMOK_ANCHOR,
            "refuge": ORG_INN,
            "base": {
                "route_id": STAGE_ID,
                "login_anchor": ORG_INN,
                "goal": VALORMOK_ANCHOR,
                "out": p5_out,
                "out_dense_org_to_bridge": org_to_bridge,
                "back": list(reversed(p5_out)),
            },
            "valormok_flightmaster": {
                "entry": 8610,
                "name": "Kroum",
                "position": VALORMOK_FM_POS,
                "stand": p5_to_fm[-1],
                "to_flightmaster": p5_to_fm,
                "from_flightmaster": p5_from_fm,
            },
            "audit": summary,
        }
        STAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STAGE_PATH.write_text(json.dumps(spec, indent=2), encoding="utf-8")
        summary["wrote"] = str(STAGE_PATH)

    if args.publish:
        draft = make_patrol_draft_v1("azshara", p5_out)
        pub = publish_to_8817("azshara", STAGE_ID, draft, overwrite=args.overwrite)
        summary["publish_8817"] = pub

    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
