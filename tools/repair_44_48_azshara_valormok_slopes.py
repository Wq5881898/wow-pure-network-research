"""Upper-layer slope/vmap-rock polyline repair for data/stages/44_48_azshara_valormok.json.

Rebuilds only the failing polylines (base.out, base.back, town_service, supply_vendor,
legs, reviewed_returns) using a 2yd terrain+vmap obstruction A* verified end-to-end
against create_default_motion_solver(1) with reject_steep_climb=True, enable_gravity=True,
unsafe_ground_transition=False, and return_chunks=OK.

Never touches any underlying physics/movement engine modules.
"""
from __future__ import annotations

import argparse
import heapq
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from agent_wow_escape_control import _chunks
from agent_wow_rectangle_return import return_chunks
from agent_wow_surface import create_default_motion_solver, unsafe_ground_transition
from contact_corridor import obstruction

STAGE_PATH = ROOT / "data/stages/44_48_azshara_valormok.json"
MMAPS_DIR = "/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps"


def densify_terrain(terrain, pts: list[list[float]], step: float = 0.5) -> list[list[float]]:
    out = [list(pts[0])]
    for a, b in zip(pts, pts[1:]):
        dist = math.hypot(b[0] - a[0], b[1] - a[1])
        n = max(1, int(math.ceil(dist / step)))
        for k in range(1, n + 1):
            t = k / n
            x = a[0] + (b[0] - a[0]) * t
            y = a[1] + (b[1] - a[1]) * t
            if k == n:
                z = b[2]
            else:
                h = terrain.terrain_sample(x, y)
                z = float(h["ground_z"]) if h and h.get("ground_z") is not None else (a[2] + (b[2] - a[2]) * t)
            out.append([round(x, 5), round(y, 5), round(z, 5)])
    return out


def verify_polyline_strict(solver, pts: list[list[float]]) -> tuple[bool, str]:
    if len(pts) < 2:
        return True, "trivial"
    # 1. Whole-path check
    try:
        res = solver.solve_path(
            pts[0], [dict(zip("xyz", p)) for p in pts[1:]],
            enable_gravity=True, reject_steep_climb=True,
        )
    except ValueError as exc:
        return False, f"whole_reject: {exc}"
    if res.steep_steps:
        return False, f"whole_steep: {res.steep_steps[0]}"
    if res.events:
        return False, f"whole_events: {res.events[:2]}"
    if unsafe_ground_transition(pts[0], res):
        return False, "whole_unsafe_ground_transition"

    # 2. Chunked checks matching worker caps (7/7 and 12/28)
    for ms, mt in ((7.0, 7.0), (12.0, 28.0)):
        origin = tuple(pts[0])
        try:
            chunks = return_chunks([dict(zip("xyz", p)) for p in pts], origin, tuple(pts[-1]), max_segment=ms, max_total=mt)
        except Exception as exc:
            return False, f"return_chunks({ms}/{mt}): {exc}"
        for idx, ch in enumerate(chunks):
            try:
                cr = solver.solve_path(origin, ch, enable_gravity=True, reject_steep_climb=True)
            except ValueError as exc:
                return False, f"chunk({ms}/{mt})[{idx}]: {exc}"
            if cr.steep_steps:
                return False, f"chunk({ms}/{mt})[{idx}] steep={cr.steep_steps[0]}"
            if cr.events:
                return False, f"chunk({ms}/{mt})[{idx}] events={cr.events[:2]}"
            if unsafe_ground_transition(origin, cr):
                return False, f"chunk({ms}/{mt})[{idx}] unsafe_ground_transition(origin={origin})"
            origin = (cr.points[-1]["x"], cr.points[-1]["y"], cr.points[-1]["z"])
    return True, "ok"


def repair_polyline_astar(
    solver,
    start: list[float],
    goal: list[float],
    orig_pts: list[list[float]],
    *,
    step: float = 2.0,
    pad: float = 26.0,
    max_slope_deg: float = 42.0,
) -> list[list[float]]:
    terrain = solver.surface.terrain
    foot_r = float(solver.surface.foot_radius)

    xs = [p[0] for p in orig_pts] + [start[0], goal[0]]
    ys = [p[1] for p in orig_pts] + [start[1], goal[1]]
    x0, x1 = min(xs) - pad, max(xs) + pad
    y0, y1 = min(ys) - pad, max(ys) + pad

    node_cache: dict[tuple[int, int], tuple[float, float, float] | None] = {}

    def sample_node(ix: int, iy: int) -> tuple[float, float, float] | None:
        key = (ix, iy)
        if key in node_cache:
            return node_cache[key]
        x = x0 + ix * step
        y = y0 + iy * step
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            node_cache[key] = None
            return None
        h = terrain.terrain_sample(x, y)
        if not h or float(h.get("water_depth") or 0.0) > 0.0 or float(h.get("slope_deg") or 99.0) > max_slope_deg:
            node_cache[key] = None
            return None
        z = float(h["ground_z"])
        # Check footprint around node so solver never clips a steep rim or vmap rock
        for j in range(8):
            ang = j * math.pi / 4.0
            hf = terrain.terrain_sample(x + foot_r * math.cos(ang), y + foot_r * math.sin(ang))
            if not hf or float(hf.get("water_depth") or 0.0) > 0.0 or float(hf.get("slope_deg") or 99.0) > 46.0:
                node_cache[key] = None
                return None
        node_cache[key] = (x, y, z)
        return node_cache[key]

    edge_cache: dict[tuple[tuple[float, float, float], tuple[float, float, float]], bool] = {}

    def edge_clear(a: tuple[float, float, float], b: tuple[float, float, float]) -> bool:
        key = (a, b)
        if key in edge_cache:
            return edge_cache[key]
        seg = densify_terrain(terrain, [list(a), list(b)], step=0.5)
        try:
            r = solver.solve_path(seg[0], [dict(zip("xyz", p)) for p in seg[1:]], enable_gravity=True, reject_steep_climb=True)
            ok = (not r.steep_steps) and (not r.events) and (not unsafe_ground_transition(seg[0], r))
        except ValueError:
            ok = False
        edge_cache[key] = ok
        return ok

    # Snap start and goal to nearest grid indices
    s_ix, s_iy = round((start[0] - x0) / step), round((start[1] - y0) / step)
    g_ix, g_iy = round((goal[0] - x0) / step), round((goal[1] - y0) / step)

    start_t = tuple(start)
    goal_t = tuple(goal)

    # Nodes are integers (ix, iy) plus special tokens 'S' and 'G'
    pq = [(math.hypot(goal[0] - start[0], goal[1] - start[1]), 0.0, "S")]
    best: dict = {"S": 0.0}
    prev: dict = {}

    # Seed valid grid neighbors near start
    def neighbors(tok):
        if tok == "S":
            for dx in range(-2, 3):
                for dy in range(-2, 3):
                    p = sample_node(s_ix + dx, s_iy + dy)
                    if p is not None and math.hypot(p[0] - start[0], p[1] - start[1]) <= step * 2.5:
                        yield (s_ix + dx, s_iy + dy), p
            if math.hypot(goal[0] - start[0], goal[1] - start[1]) <= step * 3.0:
                yield "G", goal_t
            return
        ix, iy = tok
        p0 = sample_node(ix, iy)
        if p0 is None:
            return
        if math.hypot(goal[0] - p0[0], goal[1] - p0[1]) <= step * 2.6:
            yield "G", goal_t
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1)):
            p1 = sample_node(ix + dx, iy + dy)
            if p1 is not None:
                yield (ix + dx, iy + dy), p1

    def pos_of(tok) -> tuple[float, float, float]:
        if tok == "S":
            return start_t
        if tok == "G":
            return goal_t
        return sample_node(tok[0], tok[1])

    found = False
    expansions = 0
    while pq and expansions < 6000:
        _, gcost, cur = heapq.heappop(pq)
        if gcost > best.get(cur, 1e18):
            continue
        if cur == "G":
            found = True
            break
        expansions += 1
        p0 = pos_of(cur)
        for nxt, p1 in neighbors(cur):
            h = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
            if h < 0.05:
                continue
            sl = abs(p1[2] - p0[2]) / h
            if sl > 0.95:
                continue
            # Prefer staying close to original polyline while penalizing slope
            ncost = gcost + h * (1.0 + 4.0 * sl * sl)
            if ncost >= best.get(nxt, 1e18):
                continue
            if not edge_clear(p0, p1):
                continue
            best[nxt] = ncost
            prev[nxt] = cur
            heur = math.hypot(goal[0] - p1[0], goal[1] - p1[1])
            heapq.heappush(pq, (ncost + heur, ncost, nxt))

    if not found:
        raise RuntimeError(f"A* failed to find clear path {start} -> {goal} (expansions={expansions})")

    # Reconstruct coarse path & apply greedy line-of-sight shortcutting
    coarse = []
    cur = "G"
    while cur != "S":
        coarse.append(pos_of(cur))
        cur = prev[cur]
    coarse.append(start_t)
    coarse.reverse()

    # Shortcut straight segments that are strictly clear
    smooth = [coarse[0]]
    i = 0
    while i < len(coarse) - 1:
        best_j = i + 1
        for j in range(min(len(coarse) - 1, i + 10), i + 1, -1):
            if edge_clear(coarse[i], coarse[j]):
                best_j = j
                break
        smooth.append(coarse[best_j])
        i = best_j

    dense = densify_terrain(terrain, [list(p) for p in smooth], step=0.5)
    dense[0] = list(start)
    dense[-1] = list(goal)
    return dense


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args()

    stage = json.loads(STAGE_PATH.read_text(encoding="utf-8"))
    solver = create_default_motion_solver(1, mmaps_dir=MMAPS_DIR)
    report = {"repaired": [], "already_ok": [], "failed": []}

    def fix_key(label: str, pts: list[list[float]]) -> list[list[float]]:
        ok, msg = verify_polyline_strict(solver, pts)
        if ok:
            report["already_ok"].append(label)
            return pts
        print(f"[repair] {label}: {msg} (len={len(pts)})", file=sys.stderr, flush=True)
        for max_sl in (42.0, 46.0):
            try:
                fixed = repair_polyline_astar(solver, pts[0], pts[-1], pts, step=2.0, pad=30.0, max_slope_deg=max_sl)
                ok2, msg2 = verify_polyline_strict(solver, fixed)
                if ok2:
                    report["repaired"].append({"label": label, "old_len": len(pts), "new_len": len(fixed), "old_err": msg})
                    return fixed
                print(f"[repair] {label} candidate failed verify ({max_sl}): {msg2}", file=sys.stderr, flush=True)
            except Exception as exc:
                print(f"[repair] {label} A*({max_sl}) error: {exc}", file=sys.stderr, flush=True)
        report["failed"].append({"label": label, "err": msg})
        return pts

    try:
        terrain = solver.surface.terrain
        # Snap patrol waypoints & goal Z to real terrain ground_z (eliminates Detour 0.4-0.6yd voxel float at leg starts)
        # Keep login_anchor, refuge, and vendor stand_point exact!
        def snap_ground(p: list[float]) -> list[float]:
            h = terrain.terrain_sample(p[0], p[1])
            if h and h.get("ground_z") is not None:
                return [round(float(p[0]), 5), round(float(p[1]), 5), round(float(h["ground_z"]), 5)]
            return list(p)

        new_patrol = [snap_ground(p) for p in stage["patrol"]]
        stage["patrol"] = new_patrol
        stage["goal"] = list(new_patrol[0])
        stage["base"]["goal"] = list(new_patrol[0])

        # Align endpoints of base.out / base.back / legs to snapped patrol & exact login_anchor
        stage["base"]["out"][0] = list(stage["login_anchor"])
        stage["base"]["out"][-1] = list(stage["goal"])
        stage["base"]["back"][0] = list(stage["goal"])
        stage["base"]["back"][-1] = list(stage["login_anchor"])
        n_legs = len(stage["legs"])
        for i in range(n_legs):
            stage["legs"][i][0] = list(new_patrol[i])
            stage["legs"][i][-1] = list(new_patrol[(i + 1) % n_legs])

        stage["base"]["out"] = fix_key("base.out", stage["base"]["out"])
        # Check if reverse of base.out is already strict-OK; otherwise repair base.back independently
        rev_out = list(reversed(stage["base"]["out"]))
        ok_rev, _ = verify_polyline_strict(solver, rev_out)
        if ok_rev:
            stage["base"]["back"] = rev_out
            report["repaired"].append({"label": "base.back", "note": "reversed(base.out) strict-OK"})
        else:
            stage["base"]["back"] = fix_key("base.back", stage["base"]["back"])

        ts = stage.get("town_service") or {}
        if "to_vendor" in ts:
            ts["to_vendor"] = fix_key("town_service.to_vendor", ts["to_vendor"])
        if "from_vendor" in ts:
            rev_v = list(reversed(ts["to_vendor"]))
            if verify_polyline_strict(solver, rev_v)[0]:
                ts["from_vendor"] = rev_v
                report["already_ok"].append("town_service.from_vendor(rev)")
            else:
                ts["from_vendor"] = fix_key("town_service.from_vendor", ts["from_vendor"])
        sv = ts.get("supply_vendor") or {}
        if "to_vendor" in sv:
            sv["to_vendor"] = fix_key("supply_vendor.to_vendor", sv["to_vendor"])
        if "from_vendor" in sv:
            sv["from_vendor"] = fix_key("supply_vendor.from_vendor", sv["from_vendor"])

        for i, leg in enumerate(stage.get("legs") or []):
            stage["legs"][i] = fix_key(f"legs[{i}]", leg)

        # Keep reviewed_returns stitched cleanly to the snapped goal Z
        rr = stage.get("reviewed_returns")
        if isinstance(rr, list):
            snapped_rr = 0
            for item in rr:
                if isinstance(item, dict) and isinstance(item.get("path"), list) and item["path"]:
                    if math.dist(item["path"][-1][:2], stage["goal"][:2]) < 0.2:
                        item["path"][-1] = list(stage["goal"])
                        snapped_rr += 1
            report["snapped_reviewed_returns"] = snapped_rr
        elif isinstance(rr, dict):
            for k, v in rr.items():
                if isinstance(v, list) and v and isinstance(v[0], list) and len(v[0]) == 3:
                    rr[k] = fix_key(f"reviewed_returns[{k}]", v)
                elif isinstance(v, dict) and isinstance(v.get("path"), list):
                    v["path"] = fix_key(f"reviewed_returns[{k}].path", v["path"])
    finally:
        solver.surface.close()

    if args.write and not report["failed"]:
        STAGE_PATH.write_text(json.dumps(stage, separators=(",", ":")), encoding="utf-8")
        report["wrote"] = str(STAGE_PATH)

    print(json.dumps(report, indent=2))
    if report["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
