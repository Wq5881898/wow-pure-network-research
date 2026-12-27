"""Pure-offline builder to augment Orgrimmar & Razor Hill milestone graphs with Innkeeper & Wolf Mount Vendor corridors.

Uses ONLY local Detour mmaps (ResidentNav) and static AzerothCore SQL files + FactionTemplate.dbc.
Never touches live game sessions or the live MySQL database.
Preserves all existing anchors, NPCs, milestones, and verified corridors in both JSON files.
"""
import json
import math
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_rectangle_return import return_chunks
from agent_wow_surface_plan import load_faction_table
from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope


DEFAULT_SQL_DIR = Path(
    os.environ.get(
        'AGENT_WOW_AC_SQL_DIR',
        '/mnt/c/Azerothcore/azerothcore-wotlk/data/sql/base/db_world'
        if os.name != 'nt'
        else r'C:\Azerothcore\azerothcore-wotlk\data\sql\base\db_world',
    )
)

# Verified against C:\Azerothcore\azerothcore-wotlk\data\sql\base\db_world\{creature.sql, creature_template.sql, gameobject.sql}
ORGRIMMAR_NEW_NPCS = {
    'innkeeper': {
        'entry': 6929,
        'name': 'Innkeeper Gryshka',
        'position': [1633.99, -4439.37, 15.7597],
        'can_bind': True,
        'bind_spell': 3286,
    },
    'mount_vendor': {
        'entry': 3362,
        'name': 'Ogunaro Wolfrunner',
        'position': [2159.36, -4653.74, 49.9849],
        'can_sell_mounts': True,
        'mount_items': {
            'lv20_60pct': [1132, 5665, 5668, 46099],
            'lv40_100pct': [18796, 18797, 18798],
        },
    },
    'inn_mailbox': {
        'entry': 195554,
        'name': 'Mailbox (Valley of Strength Inn)',
        'position': [1657.87, -4433.03, 17.4818],
    },
}

RAZORHILL_NEW_NPCS = {
    'innkeeper': {
        'entry': 6928,
        'name': 'Innkeeper Grosk',
        'position': [340.362, -4686.29, 16.5411],
        'can_bind': True,
        'bind_spell': 3286,
    },
}


def load_static_spawns_from_sql(sql_dir, *, map_id=1, x_range, y_range):
    """Parse static creature spawns in bounding box purely from AzerothCore SQL text files (zero DB calls)."""
    sql_dir = Path(sql_dir)
    templates = {}
    tpl_re = re.compile(
        r"^\((\d+),\d+,\d+,\d+,\d+,\d+,'((?:\\'|[^'])*)',(?:'(?:\\'|[^'])*'|NULL),(?:'(?:\\'|[^'])*'|NULL),"
        r"\d+,(\d+),(\d+),\d+,(\d+),\d+,"
    )
    # Also capture type and rank via split if needed; simpler: parse fields cleanly after name/subname/icon
    with (sql_dir / 'creature_template.sql').open(encoding='utf-8', errors='ignore') as f:
        for line in f:
            if not line.startswith('('):
                continue
            m = tpl_re.match(line)
            if not m:
                continue
            entry = int(m.group(1))
            name = m.group(2).replace("\\'", "'")
            min_lv, max_lv, faction = int(m.group(3)), int(m.group(4)), int(m.group(5))
            templates[entry] = {
                'name': name,
                'min': min_lv,
                'max': max_lv,
                'faction': faction,
                'rank': 0,
                'type': 7,
            }

    spawns = []
    cr_re = re.compile(
        r"^\((\d+),(\d+),0,0,(\d+),\d+,\d+,\d+,\d+,\d+,([-\d.]+),([-\d.]+),([-\d.]+),[-\d.]+,\d+,([-\d.]+),"
    )
    x0, x1 = x_range
    y0, y1 = y_range
    with (sql_dir / 'creature.sql').open(encoding='utf-8', errors='ignore') as f:
        for line in f:
            if not line.startswith('('):
                continue
            m = cr_re.match(line)
            if not m:
                continue
            if int(m.group(3)) != int(map_id):
                continue
            x, y, z = float(m.group(4)), float(m.group(5)), float(m.group(6))
            if not (x0 <= x <= x1 and y0 <= y <= y1):
                continue
            spawn_guid = int(m.group(1))
            entry = int(m.group(2))
            wander = float(m.group(7))
            tpl = templates.get(entry)
            if not tpl:
                continue
            name = tpl['name']
            if 'Bunny' in name or '[DND]' in name or entry in (23686,):
                continue
            spawns.append({
                'spawn': spawn_guid,
                'entry': entry,
                'name': name,
                'x': x,
                'y': y,
                'z': z,
                'wander': wander,
                'min': tpl['min'],
                'max': tpl['max'],
                'faction': tpl['faction'],
                'rank': tpl['rank'],
                'type': tpl['type'],
            })
    return spawns


def find_stand_point(nav, start_anchor, npc_pos, candidate_offsets, max_dist=3.8):
    """Try walkable candidate stand points near npc_pos and return closest valid Detour point."""
    best = None
    best_dist = float('inf')
    for dx, dy, dz in candidate_offsets:
        probe = [npc_pos[0] + dx, npc_pos[1] + dy, npc_pos[2] + dz]
        try:
            path = nav.safe_hop(start_anchor, probe)
            cand = path[-1]
            d = math.dist(cand, npc_pos)
            if d <= max_dist and d < best_dist:
                best = cand
                best_dist = d
        except Exception:
            continue
    if best is None:
        raise RuntimeError(f'failed to find walkable stand point within {max_dist}yd of {npc_pos}')
    return best, round(best_dist, 3)


def build_and_audit_corridor(nav, a, b, spawns, factions, player_level):
    path = nav.safe_hop(a, b)
    path[0] = list(a)
    path[-1] = list(b)
    chunks = return_chunks([dict(zip('xyz', p)) for p in path], a, b)
    if not chunks:
        raise RuntimeError(f'return_chunks produced empty chunks for {a} -> {b}')
    metrics = audit_corridor(path, spawns, factions, player_level=player_level)
    if metrics['hostile_blockers'] or metrics['strict_hostile_violations']:
        raise RuntimeError(f'hostile audit failed: {metrics}')
    return path, {
        'pts': len(path),
        'chunks': len(chunks),
        'len_yd': metrics['length_yd'],
        'max_5yd_slope': round(max_5yd_slope(path), 4),
    }


def audit_existing_path(path, spawns, factions, player_level):
    chunks = return_chunks([dict(zip('xyz', p)) for p in path], path[0], path[-1])
    if not chunks:
        raise RuntimeError('return_chunks produced empty chunks for composed path')
    metrics = audit_corridor(path, spawns, factions, player_level=player_level)
    if metrics['hostile_blockers'] or metrics['strict_hostile_violations']:
        raise RuntimeError(f'hostile audit failed: {metrics}')
    return path, {
        'pts': len(path),
        'chunks': len(chunks),
        'len_yd': metrics['length_yd'],
        'max_5yd_slope': round(max_5yd_slope(path), 4),
    }


def chain_paths(*paths):
    out = []
    for p in paths:
        if not p:
            continue
        if not out:
            out.extend([list(pt) for pt in p])
        else:
            start_idx = 1 if math.dist(out[-1], p[0]) < 0.05 else 0
            out.extend([list(pt) for pt in p[start_idx:]])
    return out


def update_orgrimmar(nav, factions, sql_dir):
    path = ROOT / 'data/towns/orgrimmar_milestones.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    spawns = load_static_spawns_from_sql(sql_dir, map_id=1, x_range=(1500, 2260), y_range=(-4950, -4200))

    anchors = doc['anchors']
    npcs = doc['npcs']
    corridors = doc['verified_corridors']

    # Add missing NPCs while preserving all existing entries
    for k, v in ORGRIMMAR_NEW_NPCS.items():
        npcs[k] = v

    # Find walkable stand points for 6929 Gryshka, 3362 Ogunaro, 195554 Inn Mailbox
    inn_pos = npcs['innkeeper']['position']
    innkeeper_stand, inn_dist = find_stand_point(
        nav,
        anchors['drag_entry'],
        inn_pos,
        [
            (-2.0, 0.8, 0.0),
            (-1.8, 1.2, 0.0),
            (-2.2, 0.0, 0.0),
            (-1.5, -1.5, 0.0),
            (0.0, 2.0, 0.0),
            (2.0, 0.0, 0.0),
        ],
        max_dist=3.8,
    )
    ogu_pos = npcs['mount_vendor']['position']
    ogunaro_stand, ogu_dist = find_stand_point(
        nav,
        anchors['kildar_stand'],
        ogu_pos,
        [
            (-2.0, 0.5, 0.0),
            (-2.0, 0.0, 0.0),
            (-1.8, -1.0, 0.0),
            (-2.5, 0.0, 0.0),
            (0.0, 2.0, 0.0),
        ],
        max_dist=3.8,
    )
    inn_mb_pos = npcs['inn_mailbox']['position']
    inn_mb_stand, inn_mb_dist = find_stand_point(
        nav,
        innkeeper_stand,
        inn_mb_pos,
        [
            (-1.8, -1.0, 0.0),
            (1.5, -1.5, 0.0),
            (-2.0, 0.0, 0.0),
            (0.0, -2.0, 0.0),
            (2.0, 0.0, 0.0),
        ],
        max_dist=3.8,
    )

    anchors['innkeeper_stand'] = innkeeper_stand
    anchors['ogunaro_stand'] = ogunaro_stand
    anchors['inn_mailbox_stand'] = inn_mb_stand

    stand_dists = doc.setdefault('stand_distances_yd', {})
    stand_dists.update({
        'warrior_trainer': round(math.dist(anchors['grezz_stand'], npcs['warrior_trainer']['position']), 3),
        'riding_trainer': round(math.dist(anchors['kildar_stand'], npcs['riding_trainer']['position']), 3),
        'mount_vendor': ogu_dist,
        'mailbox': round(math.dist(anchors['mailbox_stand'], npcs['mailbox']['position']), 3),
        'vendor': round(math.dist(anchors['vendor_stand'], npcs['vendor']['position']), 3),
        'innkeeper': inn_dist,
        'inn_mailbox': inn_mb_dist,
    })

    # Direct local Detour pairs (short/single-district hops with clean navmesh)
    direct_pairs = {
        'drag_entry_to_innkeeper': (anchors['drag_entry'], innkeeper_stand),
        'innkeeper_to_drag_entry': (innkeeper_stand, anchors['drag_entry']),
        'innkeeper_to_inn_mailbox': (innkeeper_stand, inn_mb_stand),
        'inn_mailbox_to_innkeeper': (inn_mb_stand, innkeeper_stand),
        'inn_mailbox_to_drag_entry': (inn_mb_stand, anchors['drag_entry']),
        'drag_entry_to_inn_mailbox': (anchors['drag_entry'], inn_mb_stand),
        'riding_trainer_to_mount_vendor': (anchors['kildar_stand'], ogunaro_stand),
        'mount_vendor_to_riding_trainer': (ogunaro_stand, anchors['kildar_stand']),
        'mount_vendor_to_mailbox': (ogunaro_stand, anchors['mailbox_stand']),
        'mailbox_to_mount_vendor': (anchors['mailbox_stand'], ogunaro_stand),
        'mailbox_to_riding_trainer': (anchors['mailbox_stand'], anchors['kildar_stand']),
        'riding_trainer_to_warrior_trainer': (anchors['kildar_stand'], anchors['grezz_stand']),
        'vendor_to_mailbox': (anchors['vendor_stand'], anchors['mailbox_stand']),
    }

    audit_metrics = doc.setdefault('audit_metrics', {})
    added_names = []
    for cname, (a, b) in direct_pairs.items():
        pts, m = build_and_audit_corridor(nav, a, b, spawns, factions, player_level=20)
        corridors[cname] = pts
        audit_metrics[cname] = m
        added_names.append(cname)

    # Reverse of existing verified drag_entry_to_warrior_trainer (through The Drag)
    warrior_to_drag = list(reversed([list(pt) for pt in corridors['drag_entry_to_warrior_trainer']]))
    pts, m = audit_existing_path(warrior_to_drag, spawns, factions, player_level=20)
    corridors['warrior_trainer_to_drag_entry'] = pts
    audit_metrics['warrior_trainer_to_drag_entry'] = m
    added_names.append('warrior_trainer_to_drag_entry')

    # Composed cross-district convenience corridors (stitched from verified Detour legs & re-audited)
    composed = {
        'innkeeper_to_warrior_trainer': chain_paths(
            corridors['innkeeper_to_drag_entry'],
            corridors['drag_entry_to_warrior_trainer'],
        ),
        'warrior_trainer_to_innkeeper': chain_paths(
            corridors['warrior_trainer_to_drag_entry'],
            corridors['drag_entry_to_innkeeper'],
        ),
        'innkeeper_to_riding_trainer': chain_paths(
            corridors['innkeeper_to_drag_entry'],
            corridors['drag_entry_to_warrior_trainer'],
            corridors['warrior_trainer_to_riding_trainer'],
        ),
        'mount_vendor_to_innkeeper': chain_paths(
            corridors['mount_vendor_to_riding_trainer'],
            corridors['riding_trainer_to_warrior_trainer'],
            corridors['warrior_trainer_to_drag_entry'],
            corridors['drag_entry_to_innkeeper'],
        ),
        'mailbox_to_innkeeper': chain_paths(
            corridors['mailbox_to_riding_trainer'],
            corridors['riding_trainer_to_warrior_trainer'],
            corridors['warrior_trainer_to_drag_entry'],
            corridors['drag_entry_to_innkeeper'],
        ),
        'vendor_to_innkeeper': chain_paths(
            corridors['vendor_to_mailbox'],
            corridors['mailbox_to_riding_trainer'],
            corridors['riding_trainer_to_warrior_trainer'],
            corridors['warrior_trainer_to_drag_entry'],
            corridors['drag_entry_to_innkeeper'],
        ),
    }
    for cname, raw_pts in composed.items():
        pts, m = audit_existing_path(raw_pts, spawns, factions, player_level=20)
        corridors[cname] = pts
        audit_metrics[cname] = m
        added_names.append(cname)

    # Enrich lv20_warrior & lv40_warrior milestones additively (preserve existing keys)
    lv20 = doc.setdefault('milestones', {}).setdefault('lv20_warrior', {})
    lv20['mount_vendor'] = {
        'npc': 'mount_vendor',
        'entry': 3362,
        'default_item': 1132,
        'items': [1132, 5665, 5668, 46099],
        'cost_copper': 10000,
        'note': '60% Orc Wolf Mount (1g, learned via CMSG_USE_ITEM spell 55884)',
    }
    lv20['innkeeper'] = {
        'npc': 'innkeeper',
        'entry': 6929,
        'bind_spell': 3286,
        'note': 'Bind Hearthstone at Valley of Strength Inn (CMSG_BINDER_ACTIVATE 0x1B5)',
    }
    lv40 = doc.setdefault('milestones', {}).setdefault('lv40_warrior', {})
    lv40['mount_vendor'] = {
        'npc': 'mount_vendor',
        'entry': 3362,
        'default_item': 18796,
        'items': [18796, 18797, 18798],
        'cost_copper': 100000,
        'note': '100% Swift Orc Wolf Mount (10g)',
    }

    doc['description'] = (
        'Reusable Horde Warrior city milestone service graph in Orgrimmar '
        '(Valley of Strength Inn 6929 Gryshka + Inn Mailbox 195554 <-> Drag <-> '
        'Hall of the Brave 3353 Grezz Ragefist <-> Riding Trainer 4752 Kildar <-> '
        'Wolf Mount Vendor 3362 Ogunaro Wolfrunner <-> Valley of Honor Mailbox 195556 <-> '
        'Repair/Sell Vendor 3409 Zendo\'jian). Single-session execution via '
        'scripts/learn_riding_mount_once.py or scripts/city_milestone_runner.py.'
    )

    path.write_text(json.dumps(doc, indent=2) + '\n', encoding='utf-8')
    return {'file': str(path), 'stand_distances_yd': stand_dists, 'added_corridors': {k: audit_metrics[k] for k in added_names}}


def update_razorhill(nav, factions, sql_dir):
    path = ROOT / 'data/towns/razorhill_milestones.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    spawns = load_static_spawns_from_sql(sql_dir, map_id=1, x_range=(150, 450), y_range=(-4950, -4550))

    anchors = doc['anchors']
    npcs = doc['npcs']
    corridors = doc['verified_corridors']

    for k, v in RAZORHILL_NEW_NPCS.items():
        npcs[k] = v

    inn_pos = npcs['innkeeper']['position']
    innkeeper_stand, inn_dist = find_stand_point(
        nav,
        anchors['mailbox_stand'],
        inn_pos,
        [
            (-1.5, -1.8, 0.0),
            (-1.8, -1.2, 0.0),
            (-2.0, 0.0, 0.0),
            (0.0, -2.0, 0.0),
            (-1.2, -2.0, 0.0),
            (1.5, -1.5, 0.0),
        ],
        max_dist=3.8,
    )

    anchors['innkeeper_stand'] = innkeeper_stand
    doc.setdefault('stand_distances_yd', {})['innkeeper'] = inn_dist

    new_pairs = {
        'rh_anchor_to_innkeeper': (anchors['rh_anchor'], innkeeper_stand),
        'innkeeper_to_rh_anchor': (innkeeper_stand, anchors['rh_anchor']),
        'mailbox_to_innkeeper': (anchors['mailbox_stand'], innkeeper_stand),
        'innkeeper_to_mailbox': (innkeeper_stand, anchors['mailbox_stand']),
        'tarshaw_to_innkeeper': (anchors['tarshaw_stand'], innkeeper_stand),
        'innkeeper_to_tarshaw': (innkeeper_stand, anchors['tarshaw_stand']),
        'wuark_to_innkeeper': (anchors['wuark_stand'], innkeeper_stand),
        'innkeeper_to_wuark': (innkeeper_stand, anchors['wuark_stand']),
    }

    audit_metrics = doc.setdefault('audit_metrics', {})
    for cname, (a, b) in new_pairs.items():
        pts, m = build_and_audit_corridor(nav, a, b, spawns, factions, player_level=9)
        corridors[cname] = pts
        audit_metrics[cname] = m

    doc['description'] = (
        'Reusable Horde Warrior Razor Hill town milestone service graph '
        '(RH Anchor [285,-4835,10.31274] <-> 3169 Tarshaw Jaggedscar <-> '
        '143981 Mailbox <-> 6928 Innkeeper Grosk <-> 3881 Grimtak Food Vendor <-> '
        '3167 Wuark Repair/Sell <-> RH Anchor).'
    )

    path.write_text(json.dumps(doc, indent=2) + '\n', encoding='utf-8')
    return {'file': str(path), 'stand_distances_yd': doc['stand_distances_yd'], 'added_corridors': {k: audit_metrics[k] for k in new_pairs}}


def main():
    factions = load_faction_table()
    with ResidentNav(1) as nav:
        org = update_orgrimmar(nav, factions, DEFAULT_SQL_DIR)
        rh = update_razorhill(nav, factions, DEFAULT_SQL_DIR)
    print(json.dumps({'orgrimmar': org, 'razorhill': rh}, indent=2))


if __name__ == '__main__':
    main()
