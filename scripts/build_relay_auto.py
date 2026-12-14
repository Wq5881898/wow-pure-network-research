"""Generic fast offline relay builder using ResidentNav, safe_hop subdivision, and dual-tier spawn audit."""
import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_field_guard import segment_distance
from agent_wow_rectangle_return import return_chunks
from agent_wow_surface_plan import DEFAULT_MMAPS, blockers as raw_blockers, load_faction_table
from leveling_ops import query_map_spawns


class ResidentNav:
    """Persistent Detour nav server wrapper (avoids per-hop mmap cold load)."""

    def __init__(self, map_id=1, nav_bin=None, mmaps=None):
        res_nav = Path(nav_bin or os.environ.get('AGENT_WOW_RESIDENT_NAV', str(ROOT / '.cache/region_nav_resident')))
        mmaps_dir = str(mmaps or os.environ.get('AGENT_WOW_MMAPS', DEFAULT_MMAPS))
        self.map_id = int(map_id)
        self.proc = subprocess.Popen(
            [str(res_nav), '--server', mmaps_dir, str(self.map_id)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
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

    def safe_hop(self, a, b, depth=0, max_depth=3):
        try:
            return self.query(a, b)
        except Exception as exc:
            if depth >= max_depth:
                raise
            mx, my, mz = (a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0, (a[2] + b[2]) / 2.0
            dx, dy = b[0] - a[0], b[1] - a[1]
            span = math.hypot(dx, dy) or 1.0
            nx, ny = -dy / span, dx / span
            for offset in (0.0, 4.0, -4.0, 8.0, -8.0, 14.0, -14.0):
                try:
                    mid = [mx + nx * offset, my + ny * offset, mz]
                    p1 = self.safe_hop(a, mid, depth + 1, max_depth)
                    p2 = self.safe_hop(p1[-1], b, depth + 1, max_depth)
                    return p1 + p2[1:]
                except Exception:
                    continue
            raise exc

    def chain(self, start, targets):
        out = [list(start)]
        cur = list(start)
        for target in targets:
            leg = self.safe_hop(cur, list(target))
            out.extend(leg[1:])
            cur = leg[-1]
        return out

    def close(self):
        try:
            self.proc.stdin.write('QUIT\n')
            self.proc.stdin.flush()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def max_5yd_slope(pts):
    best = 0.0
    for i in range(max(0, len(pts) - 10)):
        a, b = pts[i], pts[i + 10]
        horiz = math.hypot(b[0] - a[0], b[1] - a[1])
        if horiz > 1.0:
            best = max(best, abs(b[2] - a[2]) / horiz)
    return best


def audit_corridor(path, spawns, factions, *, player_level, strict_hostile_floor=35.0):
    """Dual-tier audit: hard gate on hostile spawns (plus strict floor), soft count on neutral spawns."""
    xs = [p[0] for p in path]
    ys = [p[1] for p in path]
    x0, x1 = min(xs) - 80.0, max(xs) + 80.0
    y0, y1 = min(ys) - 80.0, max(ys) + 80.0

    local = [s for s in spawns if x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1]
    spawns_guid = [dict(s, guid=s['spawn']) for s in local]
    hostile_blockers = raw_blockers(path, rows=spawns_guid, factions=factions, player_level=int(player_level))

    min_hostile_margin = float('inf')
    strict_hostile_violations = []
    neutral_overlaps = 0
    for s in local:
        f = factions.get(s['faction'])
        is_hostile = bool(f and s.get('type') != 8 and (f[5] & 5 or 2 in f[6:10]))
        gate = max(5, min(45, 18 + s['max'] - int(player_level))) + 3 + s.get('wander', 0)
        if s.get('rank') or s['max'] > int(player_level):
            gate = max(float(strict_hostile_floor), float(gate))
        gap = min(segment_distance([s['x'], s['y'], s['z']], a, b) for a, b in zip(path, path[1:]))
        if is_hostile:
            margin = gap - gate
            if margin < min_hostile_margin:
                min_hostile_margin = margin
            if gap < gate:
                strict_hostile_violations.append({
                    'spawn': s['spawn'],
                    'entry': s['entry'],
                    'name': s.get('name', ''),
                    'gap': round(gap, 2),
                    'gate': round(gate, 2),
                })
        elif gap < gate:
            neutral_overlaps += 1

    length = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
    return {
        'length_yd': round(length, 2),
        'points': len(path),
        'max_5yd_slope': round(max_5yd_slope(path), 3),
        'hostile_blockers': len(hostile_blockers),
        'strict_hostile_violations': strict_hostile_violations,
        'min_hostile_margin_yd': round(min_hostile_margin, 2) if math.isfinite(min_hostile_margin) else None,
        'neutral_overlaps': neutral_overlaps,
    }


def build_relay_spec(
    *,
    stage_id,
    area,
    map_id,
    start,
    goal,
    via,
    start_level,
    stop_level,
    min_start_health=280,
    min_durability_ratio=0.8,
    character_profile=None,
    nav=None,
    spawns=None,
    factions=None,
    also_check_level_minus_one=True,
):
    spawns = query_map_spawns(int(map_id)) if spawns is None else spawns
    if not spawns:
        raise ValueError(f'world spawn review unavailable for map {map_id}')
    factions = load_faction_table() if factions is None else factions

    owns_nav = nav is None
    nav_ctx = ResidentNav(map_id) if owns_nav else nav
    try:
        out = nav_ctx.chain(start, [*via, goal])
        back = nav_ctx.chain(goal, [*reversed(via), start])
    finally:
        if owns_nav:
            nav_ctx.close()

    if math.dist(out[0], start) > 0.01 or math.dist(out[-1], goal) > 0.01:
        raise ValueError(f'out endpoint mismatch: {math.dist(out[0], start):.4f}, {math.dist(out[-1], goal):.4f}')
    if math.dist(back[0], goal) > 0.01 or math.dist(back[-1], start) > 0.01:
        raise ValueError(f'back endpoint mismatch: {math.dist(back[0], goal):.4f}, {math.dist(back[-1], start):.4f}')

    return_chunks([dict(zip('xyz', pt)) for pt in out], start, goal)
    return_chunks([dict(zip('xyz', pt)) for pt in back], goal, start)

    metrics = {}
    for label, path in (('out', out), ('back', back)):
        m = audit_corridor(path, spawns, factions, player_level=start_level)
        if m['hostile_blockers'] or m['strict_hostile_violations']:
            raise ValueError(f'{label} failed Lv{start_level} hostile gate: {m}')
        if also_check_level_minus_one and start_level > 1:
            m_prev = audit_corridor(path, spawns, factions, player_level=start_level - 1)
            if m_prev['hostile_blockers']:
                raise ValueError(f'{label} failed Lv{start_level - 1} hostile gate: {m_prev}')
        metrics[label] = m

    xs = [p[0] for p in out + back]
    ys = [p[1] for p in out + back]
    bounds = [math.floor(min(xs) - 10), math.ceil(max(xs) + 10),
              math.floor(min(ys) - 10), math.ceil(max(ys) + 10)]

    spec = dict(
        stage_id=stage_id,
        profile='AzerothCore 3.3.5a / Horde Orc Warrior',
        area=area,
        character_profile=character_profile or {'race': 2, 'class_id': 1},
        map=int(map_id),
        bounds=bounds,
        login_anchor=list(start),
        goal=list(goal),
        refuge=list(start),
        patrol=[],
        entries=[],
        level_band=[max(1, int(start_level) - 2), int(stop_level)],
        start_level=int(start_level),
        stop_level=int(stop_level),
        entry_wait_seconds=12,
        require_static_corridor_clear=True,
        survey_only=True,
        settle_at_survey_goal=True,
        world_rows_file=f'data/world_creatures_map{int(map_id)}.json',
        min_start_health=int(min_start_health),
        min_durability_ratio=float(min_durability_ratio),
        base=dict(
            route_id=stage_id,
            login_anchor=list(start),
            goal=list(goal),
            out=out,
            back=back,
        ),
    )
    return spec, metrics


def _parse_xyz(text):
    parts = [float(v.strip()) for v in text.split(',')]
    if len(parts) != 3:
        raise argparse.ArgumentTypeError(f'expected x,y,z triple, got: {text}')
    return parts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage-id', required=True)
    parser.add_argument('--area', required=True)
    parser.add_argument('--map', type=int, default=1)
    parser.add_argument('--start', type=_parse_xyz, required=True)
    parser.add_argument('--goal', type=_parse_xyz, required=True)
    parser.add_argument('--via', action='append', default=[], type=_parse_xyz,
                        help='Intermediate x,y,z waypoint (repeatable)')
    parser.add_argument('--start-level', type=int, required=True)
    parser.add_argument('--stop-level', type=int, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--overwrite', action='store_true')
    args = parser.parse_args()

    if not args.output.parent.is_dir():
        parser.error('output parent does not exist')
    spec, metrics = build_relay_spec(
        stage_id=args.stage_id,
        area=args.area,
        map_id=args.map,
        start=args.start,
        goal=args.goal,
        via=args.via,
        start_level=args.start_level,
        stop_level=args.stop_level,
    )
    mode = 'w' if args.overwrite else 'x'
    with args.output.open(mode, encoding='utf-8') as handle:
        json.dump(spec, handle, separators=(',', ':'))
        handle.write('\n')
    print(json.dumps({'file': str(args.output), 'metrics': metrics}, ensure_ascii=False))


if __name__ == '__main__':
    main()
