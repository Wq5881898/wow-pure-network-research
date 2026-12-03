"""Live path risk assessment using center-distance GetAggroRange base 18 + 3 yd margin."""
import math
from agent_wow_combat_control import estimated_position


class CandidateRouteUnavailable(RuntimeError):
    pass


def segment_distance(p, a, z):
    vx = z[0] - a[0]
    vy = z[1] - a[1]
    vz = z[2] - a[2]
    den = vx * vx + vy * vy + vz * vz
    if den:
        t = ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy + (p[2] - a[2]) * vz) / den
        if t < 0.0:
            t = 0.0
        elif t > 1.0:
            t = 1.0
    else:
        t = 0.0
    dx = p[0] - (a[0] + t * vx)
    dy = p[1] - (a[1] + t * vy)
    dz = p[2] - (a[2] + t * vz)
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _build_blocks(path, block_size=32):
    blocks = []
    n = len(path) - 1
    for start in range(0, n, block_size):
        end = min(n, start + block_size)
        pts = path[start:end + 1]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        zs = [p[2] for p in pts]
        segs = []
        for i in range(start, end):
            a = path[i]
            z = path[i + 1]
            vx = z[0] - a[0]
            vy = z[1] - a[1]
            vz = z[2] - a[2]
            segs.append((a[0], a[1], a[2], vx, vy, vz, vx * vx + vy * vy + vz * vz))
        blocks.append((min(xs), max(xs), min(ys), max(ys), min(zs), max(zs), segs))
    return blocks


def _min_path_distance(px, py, pz, blocks):
    best_sq = math.inf
    for x0, x1, y0, y1, z0, z1, segs in blocks:
        bx = x0 - px if px < x0 else (px - x1 if px > x1 else 0.0)
        by = y0 - py if py < y0 else (py - y1 if py > y1 else 0.0)
        bz = z0 - pz if pz < z0 else (pz - z1 if pz > z1 else 0.0)
        if bx * bx + by * by + bz * bz >= best_sq:
            continue
        for ax, ay, az, vx, vy, vz, den in segs:
            if den:
                t = ((px - ax) * vx + (py - ay) * vy + (pz - az) * vz) / den
                if t < 0.0:
                    t = 0.0
                elif t > 1.0:
                    t = 1.0
            else:
                t = 0.0
            dx = px - (ax + t * vx)
            dy = py - (ay + t * vy)
            dz = pz - (az + t * vz)
            d2 = dx * dx + dy * dy + dz * dz
            if d2 < best_sq:
                best_sq = d2
    return math.sqrt(best_sq)


def assess(state, here, points, target, hostile_entries, now, attackers, *,
           selected_min=None, selected_max=None, max_level_delta=1,
           max_defend_level_delta=2, allow_pass_fightable=False):
    if not state.get('transport_poll', {}).get('caught_up'):
        raise RuntimeError('movement transport unknown')
    if attackers - ({target['guid']} if target else set()):
        raise RuntimeError('extra actual attacker during movement')
    path = [(float(here[0]), float(here[1]), float(here[2]))] + [
        (float(p['x']), float(p['y']), float(p['z'])) for p in points
    ]
    blocks = _build_blocks(path) if len(path) > 1 else []
    records = []
    hx, hy, hz = path[0]
    self_level = state['self']['level']
    hunt_delta = int(max_level_delta)
    defend_delta = int(max_defend_level_delta)
    danger_delta = max(hunt_delta, defend_delta)
    minimum = self_level - 1 if selected_min is None else selected_min
    maximum = self_level if selected_max is None else min(self_level + hunt_delta, selected_max)
    target_guid = target['guid'] if target else None
    for o in state['visible_objects']:
        if o.get('entry') not in hostile_entries or not o.get('movement') or o.get('health', 0) <= 0:
            continue
        lv = o.get('level', 99)
        rank = int(o.get('rank') or 0)
        if target_guid is not None and o['guid'] == target_guid and minimum <= lv <= maximum:
            continue
        pos, source = estimated_position(o, now)
        future = estimated_position(o, now + 2000)[0] if o.get('server_motion') else pos
        d1 = _min_path_distance(pos[0], pos[1], pos[2], blocks)
        d2 = _min_path_distance(future[0], future[1], future[2], blocks) if future is not pos else d1
        distance = d1 if d1 <= d2 else d2
        threshold = max(5, min(45, 18 + lv - self_level)) + 3
        is_danger = rank > 0 or lv > self_level + danger_delta
        is_fightable = rank == 0 and isinstance(lv, (int, float)) and 1 <= lv <= self_level + defend_delta
        block = distance < threshold
        if is_danger and distance < 35:
            block = True
        if allow_pass_fightable and is_fightable and not is_danger:
            block = False
        records.append({
            'guid': o['guid'],
            'entry': o['entry'],
            'level': lv,
            'rank': rank,
            'fightable': is_fightable,
            'high_danger': is_danger,
            'current_player_distance': math.hypot(hx - pos[0], hy - pos[1], hz - pos[2]),
            'path_distance': distance,
            'threshold': threshold,
            'base_detection': 18,
            'rate': 1,
            'model_margin': 3,
            'blocked': block,
            'source': source,
        })
    return records
