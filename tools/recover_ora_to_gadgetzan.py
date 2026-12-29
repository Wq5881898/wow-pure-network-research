"""Clean Detour-only corpse recovery + town repair for Ora (char_guid=14) back to Gadgetzan anchor.

Uses official scripts/corpse_recovery_run.py (--follow-corridor --wait-full-hp, NEVER Spirit Healer)
with a verified dry, hostile-clear reclaim point within 33yd of the corpse and the proven Gadgetzan
north-east gate return corridor, followed by default_town_service repair at 8129 Wrinkle Goodsteel
to 100% durability.
"""
import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_liquid import OutdoorLiquidMap
from agent_wow_rectangle_return import return_chunks
from agent_wow_surface import create_default_motion_solver
from agent_wow_surface_plan import load_faction_table
from build_barrens_12_20_5yd_candidates import resample_path_5yd
from build_relay_auto import ResidentNav, audit_corridor
from leveling_chain import default_town_service, query_live_corpse
from leveling_ops import query_map_spawns
from leveling_postcheck import query_live_db


def pick_safe_reclaim(corpse_pos, goal, spawns, factions, liquid_map, solver):
    """Pick a dry ground point within 33yd of corpse_pos maximizing distance to nearest hostile."""
    local_h = []
    for s in spawns:
        if math.hypot(s['x'] - corpse_pos[0], s['y'] - corpse_pos[1]) > 120.0:
            continue
        f = factions.get(s['faction'])
        if f and s.get('type') != 8 and (f[5] & 5 or 2 in f[6:10]):
            local_h.append((s['x'], s['y'], s['entry'], s['name']))
    best = None
    for r in (33, 30, 27, 24, 20, 16):
        for deg in range(0, 360, 10):
            x = corpse_pos[0] + r * math.cos(math.radians(deg))
            y = corpse_pos[1] + r * math.sin(math.radians(deg))
            gz = None
            try:
                q = solver.surface.ground(x, y, corpse_pos[2])
                if q is not None and math.isfinite(float(q[2])):
                    gz = float(q[2])
            except Exception:
                pass
            if gz is None:
                ts = liquid_map.terrain_sample(x, y)
                if ts and ts.get('ground_z') is not None:
                    gz = float(ts['ground_z'])
            if gz is None:
                continue
            ts = liquid_map.terrain_sample(x, y)
            lz = ts.get('liquid_z') if ts else None
            wd = max(0.0, float(lz) - gz) if lz is not None else 0.0
            if wd > 0.2 or liquid_map.swim_at([x, y, gz]):
                continue
            d_h = min((math.hypot(x - hx, y - hy) for hx, hy, _, _ in local_h), default=999.0)
            d_g = math.hypot(x - goal[0], y - goal[1])
            score = (d_h >= 25.0, round(min(d_h, 40.0), 1), -d_g)
            if best is None or score > best[0]:
                best = (score, [round(x, 5), round(y, 5), round(gz, 5)], round(d_h, 1))
    return best[1], best[2]


def snap_z(p, liquid_map, solver):
    x, y, z = float(p[0]), float(p[1]), float(p[2])
    gz = None
    try:
        q = solver.surface.ground(x, y, z)
        if q is not None and math.isfinite(float(q[2])):
            gz = float(q[2])
    except Exception:
        pass
    if gz is None:
        ts = liquid_map.terrain_sample(x, y)
        if ts and ts.get('ground_z') is not None:
            gz = float(ts['ground_z'])
    if gz is None:
        gz = z
    return [round(x, 5), round(y, 5), round(gz, 5)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--char-guid', default='14')
    parser.add_argument('--stage', default='data/stages/40_44_tanaris_gadgetzan.json')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--skip-repair', action='store_true')
    args = parser.parse_args()

    db = query_live_db(args.char_guid)
    corpse = query_live_corpse(args.char_guid)
    if not corpse or not corpse.get('position'):
        raise RuntimeError(f'no corpse found for char {args.char_guid}: db={db}')
    ghost_pos = [float(v) for v in db['position'][:3]]
    corpse_pos = [float(v) for v in corpse['position'][:3]]

    stage = json.loads((ROOT / args.stage).read_text(encoding='utf-8'))
    anchor = list(stage['login_anchor'])
    goal = list(stage['goal'])
    back_5 = [list(p) for p in stage['base']['back']]
    out_5 = [list(p) for p in stage['base']['out']]

    maps_dir = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    mmaps_dir = '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'
    liquid_map = OutdoorLiquidMap(maps_dir, 1)
    solver = create_default_motion_solver(1, mmaps_dir=mmaps_dir)

    try:
        spawns = query_map_spawns(1)
        factions = load_faction_table()
        # First check if a clean point directly on back_5 is within 31yd of corpse_pos with 0 hostile blockers.
        direct_back_idx = None
        for i in range(len(back_5) - 1, -1, -1):
            if math.dist(back_5[i], corpse_pos) <= 31.0:
                aud_i = audit_corridor(back_5[i:], spawns, factions, player_level=40)
                if aud_i['hostile_blockers'] == 0:
                    direct_back_idx = i
                    break

        with ResidentNav(1) as nav:
            # Ghost prefix: smooth flat path from graveyard around east wall -> join_pt
            gate_out = [-7064.0, -3735.0, 9.77]
            gate_idx = min(range(len(out_5)), key=lambda i: math.hypot(out_5[i][0] - gate_out[0], out_5[i][1] - gate_out[1]))
            join_pt = out_5[gate_idx]
            via_g = [ghost_pos, snap_z([-7140.0, -3925.0, 9.0], liquid_map, solver),
                     snap_z([-7070.0, -3860.0, 9.0], liquid_map, solver), join_pt]
            g_dense = []
            for a, b in zip(via_g, via_g[1:]):
                seg = nav.safe_hop(a, b)
                g_dense.extend(seg if not g_dense else seg[1:])
            g_to_join = resample_path_5yd(g_dense)
            g_to_join[0] = ghost_pos
            g_to_join[-1] = join_pt
            for i in range(1, len(g_to_join) - 1):
                g_to_join[i] = snap_z(g_to_join[i], liquid_map, solver)

            if direct_back_idx is not None:
                reclaim_pt = back_5[direct_back_idx]
                min_hostile_yd = round(min(
                    (math.hypot(reclaim_pt[0] - s['x'], reclaim_pt[1] - s['y'])
                     for s in spawns
                     if factions.get(s['faction']) and s.get('type') != 8
                     and (factions[s['faction']][5] & 5 or 2 in factions[s['faction']][6:10])),
                    default=999.0,
                ), 1)
                out_reclaim_idx = min(range(len(out_5)), key=lambda i: math.dist(out_5[i], reclaim_pt))
                prefix_path = g_to_join + out_5[gate_idx + 1:out_reclaim_idx + 1]
                prefix_path[-1] = reclaim_pt
                retreat_path = back_5[direct_back_idx:]
            else:
                reclaim_pt, min_hostile_yd = pick_safe_reclaim(corpse_pos, goal, spawns, factions, liquid_map, solver)
                # Retreat from reclaim_pt to goal via Detour
                rec_to_goal = resample_path_5yd(nav.safe_hop(reclaim_pt, goal))
                rec_to_goal[0] = reclaim_pt
                rec_to_goal[-1] = goal
                for i in range(1, len(rec_to_goal) - 1):
                    rec_to_goal[i] = snap_z(rec_to_goal[i], liquid_map, solver)
                goal_to_rec = list(reversed(rec_to_goal))
                prefix_path = g_to_join + out_5[gate_idx + 1:] + goal_to_rec[1:]
                retreat_path = rec_to_goal + back_5[1:]
            # corpse_recovery_run reverses tail_path to walk from reclaim_pt -> anchor
            tail_path = list(reversed(retreat_path))
            road_path = [reclaim_pt]

        return_chunks([dict(zip('xyz', p)) for p in prefix_path], ghost_pos, reclaim_pt)
        return_chunks([dict(zip('xyz', p)) for p in retreat_path], reclaim_pt, anchor)
        ret_aud = audit_corridor(retreat_path, spawns, factions, player_level=40)
        pref_solve = solver.solve_path(prefix_path[0], [{'x': p[0], 'y': p[1], 'z': p[2]} for p in prefix_path[1:]],
                                       run_speed=7.0, enable_gravity=True, reject_steep_climb=True)
        ret_solve = solver.solve_path(retreat_path[0], [{'x': p[0], 'y': p[1], 'z': p[2]} for p in retreat_path[1:]],
                                      run_speed=7.0, enable_gravity=True, reject_steep_climb=True)

        info = {
            'ghost_pos': ghost_pos,
            'corpse_pos': corpse_pos,
            'reclaim_pt': reclaim_pt,
            'reclaim_dist_to_corpse_yd': round(math.dist(reclaim_pt, corpse_pos), 2),
            'reclaim_min_hostile_yd': min_hostile_yd,
            'prefix_pts': len(prefix_path),
            'prefix_solve': dict(pref_solve.summary),
            'retreat_pts': len(retreat_path),
            'retreat_yd': round(ret_aud['length_yd'], 1),
            'retreat_hostile_blockers': ret_aud['hostile_blockers'],
            'retreat_strict_violations': ret_aud['strict_hostile_violations'][:5],
            'retreat_solve': dict(ret_solve.summary),
        }
        print(json.dumps(info, indent=2, ensure_ascii=False), flush=True)
        if args.dry_run:
            return
    finally:
        solver.surface.close()

    run_id = f'ora_tanaris_corpse_{int(time.time())}'
    prefix_rel = f'.cache/auto_corpse_{run_id}_prefix.json'
    road_rel = f'.cache/auto_corpse_{run_id}_road.json'
    tail_rel = f'.cache/auto_corpse_{run_id}_tail.json'
    (ROOT / prefix_rel).write_text(json.dumps({'path': prefix_path}), encoding='utf-8')
    (ROOT / road_rel).write_text(json.dumps({'path': road_path}), encoding='utf-8')
    (ROOT / tail_rel).write_text(json.dumps({'path': tail_path}), encoding='utf-8')

    env = dict(
        os.environ,
        AGENT_WOW_CLI='/home/wowlab/wow-research/agent-wow-cli-ping35',
        AGENT_WOW_BRIDGE_DIR='/home/wowlab/wow-research/bridge-151077-ping35',
        AGENT_WOW_LOCAL_REALM_ID='1',
        AGENT_WOW_LOCAL_REALM_ADDRESS='127.0.0.1:8085',
        AGENT_WOW_MMAPS='/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps',
    )
    cmd = [
        sys.executable, '-B', str(ROOT / 'scripts/corpse_recovery_run.py'),
        '--run-id', run_id,
        '--prefix', prefix_rel,
        '--road', road_rel,
        '--tail', tail_rel,
        '--char-guid', str(args.char_guid),
        '--follow-corridor',
        '--wait-full-hp',
    ]
    print('RUNNING:', ' '.join(cmd), flush=True)
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, text=True, capture_output=True, timeout=600)
    print('CORPSE_RC=', proc.returncode, flush=True)
    if proc.stdout:
        print(proc.stdout[-2000:], flush=True)
    if proc.stderr:
        print('STDERR:', proc.stderr[-2000:], flush=True)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)

    if not args.skip_repair:
        os.environ.update(env)
        town_id = f'{run_id}_repair'
        tres = default_town_service(ROOT / args.stage, town_id, char_guid=str(args.char_guid), spec=stage)
        print('TOWN_SERVICE:', json.dumps(tres, indent=2, ensure_ascii=False), flush=True)
        print('LIVE_DB_AFTER:', json.dumps(query_live_db(args.char_guid), indent=2, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
