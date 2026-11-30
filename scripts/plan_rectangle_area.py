"""Read-only AzerothCore area inventory for a rectangle route specification."""
import argparse
import json
import math
import os
from pathlib import Path
import subprocess

from xp_targets import MYSQL, database_settings
from read_spell_dbc import DBC, load_dbc, read_format


def bounds_for(spec):
    bounds = spec.get('bounds')
    if bounds is None:
        points = spec.get('patrol', [])
        if not points or any(not valid_point(p) for p in points):
            raise ValueError('supply bounds or a list of patrol [x,y,z] coordinates')
        margin = spec.get('bounds_margin', 30)
        if type(margin) not in (int, float) or not math.isfinite(margin) or margin <= 0:
            raise ValueError('bounds_margin must be positive')
        bounds = [v for axis in (0, 1) for v in
                  (min(p[axis] for p in points) - margin, max(p[axis] for p in points) + margin)]
    if len(bounds) != 4 or not all(type(v) in (int, float) and math.isfinite(v) for v in bounds):
        raise ValueError('bounds must be [xmin, xmax, ymin, ymax]')
    a, b, c, d = bounds
    if not (a < b and c < d):
        raise ValueError('empty rectangle')
    return bounds


def valid_point(p):
    return (isinstance(p, list) and len(p) == 3
            and all(type(v) in (int, float) and math.isfinite(v) for v in p))


def patrol_points(spec):
    a, b, c, d = bounds_for(spec)
    points = spec.get('patrol', [])
    for p in points:
        if not valid_point(p) or not (a <= p[0] <= b and c <= p[1] <= d):
            raise ValueError('patrol requires in-bounds world [x,y,z] coordinates')
    return points


def world_query(sql):
    if os.name != 'nt':
        # The world DB configuration and MySQL client belong to the Windows host.
        result = subprocess.run(['/mnt/c/APP/Python/python.exe', '-X', 'utf8', '-B', '-c',
                                 'import sys,json;sys.path.insert(0,"scripts");'
                                 'from plan_rectangle_area import world_query;'
                                 'print(json.dumps(world_query(sys.stdin.read())))'],
                                input=sql, encoding='utf-8', capture_output=True, timeout=40, check=True)
        return json.loads(result.stdout)
    host, port, user, password, database = database_settings()
    result = subprocess.run([MYSQL, '-h', host, '-P', port, '-u', user,
                             '-N', '-B', '--default-character-set=utf8mb4', database, '-e', sql],
                            env={**os.environ, 'MYSQL_PWD': password}, encoding='utf-8',
                            capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError(f'world SELECT failed: {result.stderr.strip()}')
    return [json.loads(row) for row in result.stdout.split('\n') if row.strip()]


def attackable_factions():
    rows = load_dbc(DBC/'FactionTemplate.dbc', read_format('FactionTemplateEntryfmt'))[0]
    # Match the local movement classifier and include reviewed neutral wildlife.
    return sorted({189, *(r[0] for r in rows if r[5] & 5 or 2 in r[6:10])})


def measure_coverage(legs, spawns, scan_radius=30):
    """Distance from static spawn centers to the actual patrol surface."""
    def distance(p, a, b):
        delta = [z-x for x,z in zip(a,b)]
        squared = sum(v*v for v in delta)
        t = min(1, max(0, sum((x-y)*v for x,y,v in zip(p,a,delta))/squared)) if squared else 0
        return math.dist(p, [x+t*v for x,v in zip(a,delta)])

    segments = [(i,a,b) for i,leg in enumerate(legs) for a,b in zip(leg,leg[1:])]
    result = []
    for row in spawns:
        gap, leg = min(((distance(row['position'],a,b),i) for i,a,b in segments), default=(math.inf,None))
        result.append({'spawn': row['spawn'], 'entry': row['entry'], 'closest_leg': leg,
                       'distance': round(gap,2) if leg is not None else None,
                       'within_scan_range': gap <= scan_radius})
    return result


def plan(spec, map_id, level, query=world_query, factions=None):
    a, b, c, d = bounds_for(spec)
    patrol = patrol_points(spec)
    if not (type(map_id) is int and map_id >= 0 and type(level) is int and 1 <= level <= 80):
        raise ValueError('invalid map or level')
    low = 1 if spec.get('efficiency_first') else max(1, level - 3)
    area = (f'c.map={map_id} AND c.position_x BETWEEN {a} AND {b} '
            f'AND c.position_y BETWEEN {c} AND {d}')
    factions = attackable_factions() if factions is None else factions
    spawns = query(f"""SELECT JSON_OBJECT('spawn',c.guid,'entry',t.entry,'name',t.name,
                  'min',t.minlevel,'max',t.maxlevel,'position',JSON_ARRAY(c.position_x,c.position_y,c.position_z),
                  'respawn',c.spawntimesecs,'wander',c.wander_distance)
                  FROM creature c JOIN creature_template t ON t.entry=c.id1
                  WHERE {area} AND t.rank=0 AND t.type<>8
                  AND t.minlevel<={level} AND t.maxlevel>={low}
                  AND t.faction IN ({','.join(str(int(f)) for f in factions) or '0'}) ORDER BY c.guid""")
    entries = ','.join(map(str, sorted({int(r['entry']) for r in spawns}))) or '0'
    objectives = ','.join(f'q.RequiredNpcOrGo{i}' for i in range(1, 5))
    npc_objectives = ','.join(f'q.RequiredNpcOrGo{i},q.RequiredNpcOrGoCount{i}' for i in range(1, 5))
    item_objectives = ','.join(f'q.RequiredItemId{i},q.RequiredItemCount{i}' for i in range(1, 7))
    required_items = ','.join(f'q.RequiredItemId{i}' for i in range(1, 7))
    drops = query(f"""SELECT DISTINCT JSON_OBJECT('entry',t.entry,'item',l.Item)
                    FROM creature_template t JOIN creature_loot_template l ON l.Entry=t.lootid
                    WHERE t.entry IN ({entries}) AND l.Reference=0 AND l.Item>0""")
    items = ','.join(map(str, sorted({int(row['item']) for row in drops}))) or '0'
    quests = query(f"""SELECT JSON_OBJECT('quest',q.ID,'title',q.LogTitle,'minimum',q.MinLevel,
                  'npc_go',JSON_ARRAY({npc_objectives}), 'items',JSON_ARRAY({item_objectives}))
                  FROM quest_template q WHERE q.MinLevel<={level} AND (
                    EXISTS (SELECT 1 FROM creature c JOIN creature_queststarter s ON s.id=c.id1
                            WHERE {area} AND s.quest=q.ID)
                    OR EXISTS (SELECT 1 FROM creature c JOIN creature_questender s ON s.id=c.id1
                               WHERE {area} AND s.quest=q.ID)
                    OR EXISTS (SELECT 1 FROM creature_template t WHERE t.entry IN ({entries})
                               AND t.entry IN ({objectives}))
                    OR EXISTS (SELECT 1 FROM item_template i WHERE i.entry IN ({items})
                               AND i.entry IN ({required_items}))) ORDER BY q.ID""")
    ids = ','.join(map(str, (int(q['quest']) for q in quests))) or '0'
    locations = {}
    for kind, table in [('accept', 'creature_queststarter'), ('turn_in', 'creature_questender')]:
        for row in query(f"""SELECT JSON_OBJECT('quest',s.quest,'entry',c.id1,
                         'position',JSON_ARRAY(c.position_x,c.position_y,c.position_z),
                         'in_area',IF({area},1,0)) FROM creature c JOIN {table} s ON s.id=c.id1
                         WHERE c.map={map_id} AND s.quest IN ({ids}) ORDER BY s.quest,c.guid"""):
            locations.setdefault(row['quest'], {}).setdefault(kind, []).append(row)
    groups = {}
    drop_groups = {}
    by_item = {}
    for row in drops:
        by_item.setdefault(row['item'], set()).add(row['entry'])
    for quest in quests:
        quest.update(locations.get(quest['quest'], {}))
        for entry, count in zip(quest['npc_go'][::2], quest['npc_go'][1::2]):
            if count > 0 and entry > 0:
                groups.setdefault(entry, set()).add(quest['quest'])
        for item, count in zip(quest['items'][::2], quest['items'][1::2]):
            if count > 0 and item > 0:
                for entry in by_item.get(item, ()):
                    drop_groups.setdefault(entry, set()).add(quest['quest'])
    for spawn in spawns:
        spawn['quest_objective_candidates'] = sorted(groups.get(spawn['entry'], ()))
        spawn['quest_drop_candidates'] = sorted(drop_groups.get(spawn['entry'], ()))
        if patrol:
            spawn['nearest_patrol_point'] = min(range(len(patrol)), key=lambda i: math.dist(patrol[i], spawn['position']))
            spawn['patrol_point_distance'] = round(math.dist(patrol[spawn['nearest_patrol_point']], spawn['position']), 2)
    spawn_entries = {r['entry'] for r in spawns}
    batches = {}
    for quest in quests:
        for kind in ('accept', 'turn_in'):
            for stop in quest.get(kind, []):
                key = (kind, stop['entry'], tuple(stop['position']))
                batches.setdefault(key, set()).add(quest['quest'])
    patrol_order = []
    if patrol:
        pending = set(range(len(patrol)))
        origin = spec.get('goal', patrol[0])
        while pending:
            index = min(pending, key=lambda i: (math.dist(origin, patrol[i]), i))
            pending.remove(index)
            patrol_order.append(index)
            origin = patrol[index]
    return {'map': map_id, 'bounds': [a,b,c,d], 'patrol': patrol, 'level_band': [low, level],
            'scope': 'static candidates; verify faction, prerequisites, menu and credit live; only direct creature drops linked; GO links unresolved',
            'suggested_entries': sorted(spawn_entries), 'spawns': spawns, 'quests': quests,
            'shared_objectives': {entry: sorted(ids) for entry, ids in groups.items() if entry in spawn_entries},
            'shared_drops': {entry: sorted(ids) for entry, ids in drop_groups.items()},
            'quest_stops': [{'kind': kind, 'entry': entry, 'position': position, 'quests': sorted(ids)}
                            for (kind, entry, position), ids in sorted(batches.items())],
            'nearest_first_patrol_indices': patrol_order}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('spec', type=Path)
    parser.add_argument('--map', type=int, default=1)
    parser.add_argument('--level', type=int, default=18)
    args = parser.parse_args()
    print(json.dumps(plan(json.loads(args.spec.read_text(encoding='utf-8')), args.map, args.level),
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
