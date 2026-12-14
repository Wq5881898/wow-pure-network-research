"""Generate the Lv13 Far Watch -> Guard Kurall safe relay stage from local Detour and world spawns."""
import argparse
import json
import math
import os
from pathlib import Path
import subprocess

from agent_wow_field_guard import segment_distance
from agent_wow_rectangle_return import return_chunks
from agent_wow_surface_plan import DEFAULT_MMAPS, blockers as raw_blockers, load_faction_table
from leveling_ops import query_map_spawns


ROOT = Path(__file__).resolve().parents[1]
STAGE = '13_15_barrens_farwatch_to_kurall_relay'
START = [305.92584, -3701.81812, 26.84814]
GOAL = [55.2058, -2695.68994, 92.33078]

# Reviewed road climb + westward plateau bypass around hostile Sunscale Screecher (177.3, -2987.7, 93.4)
VIA = [
    [261.25839, -3695.97437, 26.2536],
    [252.7588, -3651.74268, 28.54314],
    [271.64673, -3610.6665, 31.22412],
    [280.40259, -3566.53418, 27.25835],
    [275.91583, -3521.48828, 25.89349],
    [272.69263, -3476.36353, 27.55769],
    [255.99998, -3434.6665, 30.4],
    [235.77777, -3394.22217, 34.54028],
    [212.24258, -3357.74878, 46.68542],
    [189.61235, -3318.94116, 52.81812],
    [170.31645, -3279.37988, 62.8173],
    [167.74828, -3235.7207, 73.78424],
    [165.15094, -3191.56592, 83.64761],
    [162.52438, -3146.91431, 91.8166],
    [161.9407, -3136.99194, 91.99256],
    [145.0, -3095.0, 98.29762],
    [125.0, -3050.0, 93.55823],
    [115.0, -3005.0, 92.50254],
    [112.0, -2960.0, 96.59286],
    [118.0, -2915.0, 92.04469],
    [125.33334, -2874.6665, 92.027],
    [99.87871, -2837.33301, 95.86044],
    [85.33333, -2794.6665, 96.66043],
    [65.1111, -2754.22192, 93.43459],
    [62.97298, -2709.29883, 91.86044],
]


class ResidentNav:
    def __init__(self, map_id=1):
        res_nav = Path(os.environ.get('AGENT_WOW_RESIDENT_NAV', str(ROOT / '.cache/region_nav_resident')))
        mmaps = os.environ.get('AGENT_WOW_MMAPS', DEFAULT_MMAPS)
        self.proc = subprocess.Popen(
            [str(res_nav), '--server', str(mmaps), str(int(map_id))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
        )

    def query(self, a, b):
        self.proc.stdin.write(f'{a[0]} {a[1]} {a[2]} {b[0]} {b[1]} {b[2]}\n')
        self.proc.stdin.flush()
        line = self.proc.stdout.readline().strip()
        if not line:
            raise RuntimeError('empty Detour nav response')
        data = json.loads(line)
        if data.get('status') != 'PASS':
            raise RuntimeError(f"detour nav rejected: {data.get('error') or data.get('status')}")
        pts = data.get('surface_samples') or data.get('waypoints') or []
        return [[float(p[0]), float(p[1]), float(p[2])] for p in pts]

    def safe_hop(self, a, b, depth=0):
        try:
            return self.query(a, b)
        except Exception as exc:
            if depth >= 3:
                raise
            mx, my, mz = (a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0, (a[2] + b[2]) / 2.0
            dx, dy = b[0] - a[0], b[1] - a[1]
            span = math.hypot(dx, dy) or 1.0
            nx, ny = -dy / span, dx / span
            for offset in (0.0, 4.0, -4.0, 8.0, -8.0):
                try:
                    mid = [mx + nx * offset, my + ny * offset, mz]
                    p1 = self.safe_hop(a, mid, depth + 1)
                    p2 = self.safe_hop(p1[-1], b, depth + 1)
                    return p1 + p2[1:]
                except Exception:
                    continue
            raise exc

    def close(self):
        try:
            self.proc.stdin.write('QUIT\n')
            self.proc.stdin.flush()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def max_5yd_slope(pts):
    best = 0.0
    for i in range(len(pts) - 10):
        a, b = pts[i], pts[i + 10]
        horiz = math.hypot(b[0] - a[0], b[1] - a[1])
        if horiz > 1.0:
            best = max(best, abs(b[2] - a[2]) / horiz)
    return best


def build():
    bootstrap = json.loads((ROOT / 'data/quest_routes/orc_warrior_bootstrap.json').read_text(encoding='utf-8'))
    spawns = query_map_spawns(1)
    if not spawns:
        raise ValueError('world spawn review unavailable')
    spawns_guid = [dict(s, guid=s['spawn']) for s in spawns]
    factions = load_faction_table()

    nav = ResidentNav(1)
    try:
        out = [START]
        cur = START
        for target in [*VIA, GOAL]:
            leg = nav.safe_hop(cur, target)
            out.extend(leg[1:])
            cur = leg[-1]
        back = [GOAL]
        cur = GOAL
        for target in [*reversed(VIA), START]:
            leg = nav.safe_hop(cur, target)
            back.extend(leg[1:])
            cur = leg[-1]
    finally:
        nav.close()

    if math.dist(out[0], START) > .01 or math.dist(out[-1], GOAL) > .01:
        raise ValueError('outbound Detour endpoint mismatch')
    if math.dist(back[0], GOAL) > .01 or math.dist(back[-1], START) > .01:
        raise ValueError('return Detour endpoint mismatch')

    hostile_disks = []
    neutral_disks = []
    for s in spawns:
        if not (-100 <= s['x'] <= 450 and -3800 <= s['y'] <= -2600):
            continue
        f = factions.get(s['faction'])
        is_hostile = bool(f and s.get('type') != 8 and (f[5] & 5 or 2 in f[6:10]))
        gate = max(5, min(45, 18 + s['max'] - 13)) + 3 + s['wander']
        if s['rank'] or s['max'] > 13:
            gate = max(35.0, gate)
        (hostile_disks if is_hostile else neutral_disks).append((s['x'], s['y'], s['z'], gate, s))

    metrics = {}
    for label, path, a, b in (('out', out, START, GOAL), ('back', back, GOAL, START)):
        return_chunks([dict(zip('xyz', pt)) for pt in path], a, b)
        for lv in (12, 13):
            if raw_blockers(path, rows=spawns_guid, factions=factions, player_level=lv):
                raise ValueError(f'{label} failed hostile blocker screen at level {lv}')
        min_margin = min(
            min(segment_distance([hx, hy, hz], p, q) for p, q in zip(path, path[1:])) - gate
            for hx, hy, hz, gate, _ in hostile_disks
        )
        if min_margin < 15.0:
            raise ValueError(f'{label} hostile safety margin too small: {min_margin:.2f}yd')
        slope5 = max_5yd_slope(path)
        if slope5 > 0.55:
            raise ValueError(f'{label} max 5yd slope too steep: {slope5:.3f}')
        neutral_overlaps = sum(
            1 for hx, hy, hz, gate, _ in neutral_disks
            if min(segment_distance([hx, hy, hz], p, q) for p, q in zip(path, path[1:])) < gate
        )
        metrics[label] = {
            'length_yd': round(sum(math.dist(p, q) for p, q in zip(path, path[1:])), 2),
            'points': len(path),
            'max_5yd_slope': round(slope5, 3),
            'min_hostile_margin_yd': round(min_margin, 2),
            'neutral_overlaps': neutral_overlaps,
        }

    xs = [p[0] for p in out + back]
    ys = [p[1] for p in out + back]
    bounds = [math.floor(min(xs)) - 5, math.ceil(max(xs)) + 5,
              math.floor(min(ys)) - 5, math.ceil(max(ys)) + 5]
    spec = {
        'stage_id': STAGE,
        'profile': 'AzerothCore 3.3.5a / Horde Orc Warrior',
        'character_profile': bootstrap['profile'],
        'area': 'The Barrens - Far Watch road to Guard Kurall Lv13 safe relay (offline candidate)',
        'map': 1,
        'bounds': bounds,
        'login_anchor': START,
        'goal': GOAL,
        'refuge': START,
        'out_via': VIA,
        'back_via': list(reversed(VIA)),
        'patrol': [],
        'entries': [3241, 3242, 3244, 3246, 3255],
        'level_band': [11, 15],
        'start_level': 13,
        'stop_level': 15,
        'entry_wait_seconds': 12,
        'require_static_corridor_clear': True,
        'survey_only': True,
        'settle_at_survey_goal': True,
        'world_rows_file': 'data/world_creatures_map1.json',
        'min_start_health': 280,
        'min_durability_ratio': 0.5,
        'base': {
            'route_id': STAGE,
            'login_anchor': START,
            'goal': GOAL,
            'out': out,
            'back': back,
        },
        'legs': [],
    }
    return spec, metrics


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not args.output.parent.is_dir():
        parser.error('output parent does not exist')
    spec, metrics = build()
    with args.output.open('w', encoding='utf-8') as handle:
        json.dump(spec, handle, separators=(',', ':'))
        handle.write('\n')
    print(json.dumps({'file': str(args.output), 'metrics': metrics}, ensure_ascii=False))
