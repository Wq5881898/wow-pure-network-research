"""PR18 grind selection: score nearby live units and blacklist only after failure.

Official agent-wow main is a protocol client, not a grind bot. The nearby-target
loop is workspace PR18 `scripts/growth/machine.py` / `scripts/leveling-agent.py`.
This copies scoring, occupied-skip, attacker preference, and 45s failure TTL.
It does not copy spirit-healer recovery, over-level pulls, or chase-without-exit.
"""
import math

FAILURE_BLACKLIST_SECONDS = 45
POSTKILL_DWELL_SECONDS = 5
CROWD_RADIUS = 8.0
MAX_CROWD = 2
CROWD_WEIGHT = 14
LEVEL_WEIGHT = 6
APPROACH_STEPS = (12.0, 8.0, 4.0)


def distance2d(a, b):
    return math.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1]))


def attacking_self(unit, player_guid):
    return bool(
        unit.get('in_combat')
        and unit.get('target_guid') is not None
        and str(unit['target_guid']) == str(player_guid))


def occupied(unit, player_guid):
    if not unit.get('in_combat'):
        return False
    if attacking_self(unit, player_guid):
        return False
    return True


def score(distance, crowd, target_level, player_level, max_crowd=MAX_CROWD):
    level_delta = int(target_level) - int(player_level)
    level_score = -level_delta * LEVEL_WEIGHT if level_delta else 0
    return float(distance) + min(int(crowd), int(max_crowd)) * CROWD_WEIGHT + level_score


def crowd_count(origin_xy, neighbor_xy, radius=CROWD_RADIUS):
    return sum(1 for xy in neighbor_xy if distance2d(origin_xy, xy) < radius)


def note_failure(retry_at, guid, now, seconds=FAILURE_BLACKLIST_SECONDS):
    retry_at[guid] = float(now) + float(seconds)
    return retry_at[guid]


def active_objective_counts(inventory, quest_log):
    """Count distinct relevant quests actually active in the observed log."""
    active = {row['quest'] for row in quest_log if row.get('state') == 0}
    return {int(entry): len(active.intersection(quests))
            for entry, quests in inventory.get('shared_objectives', {}).items()}


def patrol_objective_scores(inventory, objectives):
    """Use static coverage to break patrol choices, not as contact evidence."""
    scores = {}
    for row in inventory.get('surface_coverage', []):
        if row['within_scan_range']:
            key = str(row['closest_leg'])
            scores[key] = max(scores.get(key, 0), objectives.get(row['entry'], 0))
    return scores


def short_step_toward(here, dest, maximum_step=12.0, inside=None):
    """One PR18 `_move_toward` step: 12/8/4 yd at the current height."""
    dx = float(dest[0]) - float(here[0])
    dy = float(dest[1]) - float(here[1])
    dist = math.hypot(dx, dy)
    if dist <= 0.01:
        return None
    z = float(here[2]) if len(here) > 2 else 0.0
    for candidate in APPROACH_STEPS:
        step = min(float(maximum_step), candidate, dist)
        if step <= 0.01:
            continue
        point = [float(here[0]) + dx / dist * step,
                 float(here[1]) + dy / dist * step, z]
        if inside is None or inside(point):
            return point
    return None


def choose_from_scan(view, player_level, player_guid='9', neighbor_xy=(),
                     crowd_radius=CROWD_RADIUS, max_crowd=MAX_CROWD, active_objectives=None,
                     efficiency_first=False, prefer_near_level=False,
                     los_check=None, origin=None, require_los=False):
    """Pick one scan row `(distance, unit, pos, source)`.

    Self-attackers win first, nearest GUID as tiebreak. Ordinary rows use the
    PR18 score `distance + min(crowd,2)*14 + level_score`. When `los_check` and
    `origin` are provided, candidates are checked lazily in score order so open
    terrain only performs one cached VMap LoS raycast and occluded mobs never
    beat clear-LoS candidates.
    """
    attackers = []
    ranked = []
    extras = list(neighbor_xy)
    if not extras:
        extras = [row[2][:2] for row in view]
    for distance, unit, pos, source in view:
        if occupied(unit, player_guid) and not attacking_self(unit, player_guid):
            continue
        if attacking_self(unit, player_guid):
            attackers.append((float(distance), str(unit['guid']), distance, unit, pos, source))
            continue
        others = [xy for xy in extras if distance2d(pos[:2], xy) > 0.05]
        crowd = crowd_count(pos[:2], others, crowd_radius)
        if efficiency_first:
            ranking = float(distance) + min(crowd, max_crowd) * CROWD_WEIGHT
            if prefer_near_level and player_level is not None:
                level_gap = max(0, int(player_level) - int(unit.get('level', 0)))
                ranking += level_gap * 8.0
        else:
            ranking = score(distance, crowd, unit.get('level', 0), player_level, max_crowd)
        key = (0 if efficiency_first else -(active_objectives or {}).get(unit.get('entry'), 0),
               ranking,
               str(unit['guid']))
        ranked.append((key, (distance, unit, pos, source)))
    if attackers:
        attackers.sort()
        return attackers[0][2:]
    if not ranked:
        return None
    if los_check is None or origin is None:
        return min(ranked, key=lambda item: item[0])[1]
    ranked.sort(key=lambda item: item[0])
    fallback = None
    for _key, row in ranked:
        los = los_check(origin, row[2])
        if los is not False:
            return row
        if fallback is None:
            fallback = row
    return None if require_los else fallback
