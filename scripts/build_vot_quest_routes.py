"""Generate Detour-validated Valley of Trials quest corridors and plans for quests 788 & 2383."""
import json
import math
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
from agent_wow_surface_plan import load_faction_table
from leveling_ops import query_map_spawns

BIRTH = [-618.518, -4251.67, 38.718]
GORNEK_NPC = [-600.13, -4186.19, 41.27]   # entry 3143
FRANG_NPC = [-639.34, -4230.19, 38.56]    # entry 3153

# Stand ~2.2 yd in front of each NPC (well within 5yd interaction range)
GORNEK_GOAL = [-601.5, -4188.0, 41.2]
FRANG_GOAL = [-637.5, -4231.0, 38.5]


def build():
    spawns = query_map_spawns(1)
    factions = load_faction_table()
    local = [s for s in spawns if -720 <= s['x'] <= -500 and -4360 <= s['y'] <= -4100]

    out_dir = ROOT / 'data/quest_routes/corridors'
    out_dir.mkdir(parents=True, exist_ok=True)

    with ResidentNav(1) as nav:
        g_pt = nav.safe_hop(BIRTH, GORNEK_GOAL)[-1]
        f_pt = nav.safe_hop(g_pt, FRANG_GOAL)[-1]

        if math.hypot(g_pt[0] - GORNEK_NPC[0], g_pt[1] - GORNEK_NPC[1]) > 4.0:
            raise ValueError(f'Gornek stop too far: {g_pt}')
        if math.hypot(f_pt[0] - FRANG_NPC[0], f_pt[1] - FRANG_NPC[1]) > 4.0:
            raise ValueError(f'Frang stop too far: {f_pt}')

        segs = {
            'vot_birth_to_gornek': (BIRTH, g_pt, nav.safe_hop(BIRTH, g_pt)),
            'vot_gornek_to_birth': (g_pt, BIRTH, nav.safe_hop(g_pt, BIRTH)),
            'vot_gornek_to_frang': (g_pt, f_pt, nav.safe_hop(g_pt, f_pt)),
            'vot_frang_to_birth': (f_pt, BIRTH, nav.safe_hop(f_pt, BIRTH)),
        }

    summary = {}
    for name, (a, b, path) in segs.items():
        path[0] = list(a)
        path[-1] = list(b)
        m = audit_corridor(path, local, factions, player_level=1)
        if m['hostile_blockers'] or m['strict_hostile_violations']:
            raise ValueError(f'{name} failed Lv1 hostile audit: {m}')
        rel = f'data/quest_routes/corridors/{name}.json'
        (ROOT / rel).write_text(json.dumps({'path': path}, separators=(',', ':')) + '\n', encoding='utf-8')
        summary[name] = {
            'file': rel,
            'length_yd': round(sum(math.dist(p, q) for p, q in zip(path, path[1:])), 2),
            'max_5yd_slope': round(max_5yd_slope(path), 3),
            'hostile_blockers': m['hostile_blockers'],
        }

    accept_plan = {
        'version': 1,
        'map': 1,
        'source': 'Valley of Trials birth -> Gornek 3143 accept 788 -> birth',
        'escape_safe_anchors': [BIRTH],
        'steps': [
            {'kind': 'travel', 'goal': g_pt, 'corridor': 'data/quest_routes/corridors/vot_birth_to_gornek.json'},
            {'kind': 'accept', 'quest': 788, 'npc_entry': 3143},
            {'kind': 'travel', 'goal': BIRTH, 'corridor': 'data/quest_routes/corridors/vot_gornek_to_birth.json'},
        ],
    }
    turnin_plan = {
        'version': 1,
        'map': 1,
        'source': 'Valley of Trials birth -> Gornek turn-in 788 & accept 2383 -> Frang 3153 turn-in 2383 -> birth',
        'escape_safe_anchors': [BIRTH],
        'steps': [
            {'kind': 'travel', 'goal': g_pt, 'corridor': 'data/quest_routes/corridors/vot_birth_to_gornek.json'},
            {'kind': 'turn_in', 'quest': 788, 'npc_entry': 3143},
            {'kind': 'accept', 'quest': 2383, 'npc_entry': 3143, 'expected_item': 12635},
            {'kind': 'travel', 'goal': f_pt, 'corridor': 'data/quest_routes/corridors/vot_gornek_to_frang.json'},
            {'kind': 'turn_in', 'quest': 2383, 'npc_entry': 3153},
            {'kind': 'travel', 'goal': BIRTH, 'corridor': 'data/quest_routes/corridors/vot_frang_to_birth.json'},
        ],
    }
    (ROOT / 'data/quest_routes/vot_accept_788_v1.json').write_text(json.dumps(accept_plan, indent=2) + '\n', encoding='utf-8')
    (ROOT / 'data/quest_routes/vot_turnin_788_2383_v1.json').write_text(json.dumps(turnin_plan, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    build()
