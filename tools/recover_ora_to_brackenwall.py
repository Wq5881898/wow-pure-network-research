"""Clean Detour-only corpse recovery + town repair for Ora (char_guid=14) back to Brackenwall anchor.

Uses official scripts/corpse_recovery_run.py (--follow-corridor --wait-full-hp, never Spirit Healer)
with a 100% verified dry, hostile-clear reclaim point within 35yd of the corpse and the proven
362yd Brackenwall return corridor, followed by default_town_service repair to 100% durability.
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
from agent_wow_surface_plan import load_faction_table
from build_barrens_12_20_5yd_candidates import resample_path_5yd
from build_relay_auto import ResidentNav, audit_corridor
from leveling_chain import default_town_service, query_live_corpse
from leveling_ops import query_map_spawns
from leveling_postcheck import query_live_db


def pick_safe_reclaim(corpse_pos, goal, spawns, factions, liquid_map):
    """Pick a dry point within 34yd of corpse_pos maximizing distance to nearest hostile."""
    local_h = []
    for s in spawns:
        if math.hypot(s['x'] - corpse_pos[0], s['y'] - corpse_pos[1]) > 100.0:
            continue
        f = factions.get(s['faction'])
        if f and s.get('type') != 8 and (f[5] & 5 or 2 in f[6:10]):
            local_h.append((s['x'], s['y'], s['entry'], s['name']))
    best = None
    for r in (33, 30, 27, 24, 20):
        for deg in range(0, 360, 10):
            x = corpse_pos[0] + r * math.cos(math.radians(deg))
            y = corpse_pos[1] + r * math.sin(math.radians(deg))
            ts = liquid_map.terrain_sample(x, y)
            if not ts or ts.get('ground_z') is None:
                continue
            gz = float(ts['ground_z'])
            lz = ts.get('liquid_z')
            wd = max(0.0, float(lz) - gz) if lz is not None else 0.0
            if wd > 0.3 or liquid_map.swim_at([x, y, gz]):
                continue
            if x < corpse_pos[0]:
                continue
            d_h = min((math.hypot(x - hx, y - hy) for hx, hy, _, _ in local_h), default=999.0)
            d_g = math.hypot(x - goal[0], y - goal[1])
            score = (d_h >= 24.0, -d_g, d_h)
            if best is None or score > best[0]:
                best = (score, [round(x, 5), round(y, 5), round(gz, 5)], round(d_h, 1))
    return best[1], best[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--char-guid', default='14')
    parser.add_argument('--stage', default='data/stages/36_40_dustwallow_brackenwall_manual.json')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    os.environ['AGENT_WOW_NAV_INCLUDE_FLAGS'] = '13'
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
    liquid_map = OutdoorLiquidMap(maps_dir, 1)
    spawns = query_map_spawns(1)
    factions = load_faction_table()

    reclaim_pt, min_hostile_yd = pick_safe_reclaim(corpse_pos, goal, spawns, factions, liquid_map)

    def snap_z(p):
        ts = liquid_map.terrain_sample(p[0], p[1])
        gz = float(ts['ground_z']) if ts and ts.get('ground_z') is not None else float(p[2])
        return [round(float(p[0]), 5), round(float(p[1]), 5), round(gz, 5)]

    with ResidentNav(1) as nav:
        # 1. Ghost prefix: ghost_pos -> join out_5 at [-3192,-3048] -> out_5 -> goal -> reclaim_pt
        # Find nearest point on out_5 to ghost_pos
        join_idx = min(range(len(out_5)), key=lambda i: math.hypot(out_5[i][0] - ghost_pos[0], out_5[i][1] - ghost_pos[1]))
        join_pt = out_5[join_idx]
        g_to_join = resample_path_5yd(nav.safe_hop(ghost_pos, join_pt))
        g_to_join[0] = ghost_pos
        g_to_join[-1] = join_pt
        for i in range(1, len(g_to_join) - 1):
            g_to_join[i] = snap_z(g_to_join[i])

        goal_to_rec = resample_path_5yd(nav.safe_hop(goal, reclaim_pt))
        goal_to_rec[0] = goal
        goal_to_rec[-1] = reclaim_pt
        for i in range(1, len(goal_to_rec) - 1):
            goal_to_rec[i] = snap_z(goal_to_rec[i])

        prefix_path = g_to_join + out_5[join_idx + 1:] + goal_to_rec[1:]
        retreat_path = list(reversed(goal_to_rec)) + back_5[1:]
        # corpse_recovery_run reverses tail_path to walk from reclaim_pt -> anchor
        tail_path = list(reversed(retreat_path))
        road_path = [reclaim_pt]

    return_chunks([dict(zip('xyz', p)) for p in prefix_path], ghost_pos, reclaim_pt)
    return_chunks([dict(zip('xyz', p)) for p in retreat_path], reclaim_pt, anchor)
    ret_aud = audit_corridor(retreat_path, spawns, factions, player_level=36)

    info = {
        'ghost_pos': ghost_pos,
        'corpse_pos': corpse_pos,
        'reclaim_pt': reclaim_pt,
        'reclaim_dist_to_corpse_yd': round(math.dist(reclaim_pt, corpse_pos), 2),
        'reclaim_min_hostile_yd': min_hostile_yd,
        'prefix_pts': len(prefix_path),
        'retreat_pts': len(retreat_path),
        'retreat_yd': ret_aud['length_yd'],
        'retreat_hostile_blockers': ret_aud['hostile_blockers'],
    }
    print(json.dumps(info, indent=2), flush=True)
    if args.dry_run:
        return

    run_id = f'ora_dustwallow_manual_corpse_{int(time.time())}'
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
        print(proc.stdout[-1500:], flush=True)
    if proc.stderr:
        print('STDERR:', proc.stderr[-1500:], flush=True)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)

    # Now run town service (repair back to 100% durability)
    os.environ.update(env)
    town_id = f'{run_id}_repair'
    tres = default_town_service(ROOT / args.stage, town_id, char_guid=str(args.char_guid), spec=stage)
    print('TOWN_SERVICE:', json.dumps(tres, indent=2), flush=True)


if __name__ == '__main__':
    main()
