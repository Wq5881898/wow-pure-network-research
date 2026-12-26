"""Offline builder for data/towns/razorhill_milestones.json using local Detour mmaps and static spawns."""
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_rectangle_return import return_chunks
from agent_wow_surface_plan import load_faction_table
from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
from leveling_ops import query_map_spawns


RH_ANCHOR = [285.0, -4835.0, 10.31274]
TARSHAW_NPC = [311.35, -4827.79, 9.66]
MAILBOX_OBJ = [322.41, -4706.90, 14.68]
GRIMTAK_NPC = [305.72, -4665.87, 16.53]
WUARK_NPC = [358.13, -4706.73, 14.48]


def main():
    # Exclude holiday/invisible trigger bunnies (e.g. 23686 Headless Horseman Flame Bunny) from town hostile audit.
    spawns = [
        s for s in query_map_spawns(1)
        if 150 <= s['x'] <= 450 and -4950 <= s['y'] <= -4550
        and 'Bunny' not in (s.get('name') or '')
        and '[DND]' not in (s.get('name') or '')
        and s.get('entry') not in (23686,)
    ]
    factions = load_faction_table()

    with ResidentNav(1) as nav:
        tarshaw_stand = nav.safe_hop(RH_ANCHOR, [309.5, -4828.5, 9.8])[-1]
        mailbox_stand = nav.safe_hop(tarshaw_stand, [320.5, -4708.0, 14.7])[-1]
        grimtak_stand = nav.safe_hop(mailbox_stand, [307.5, -4667.5, 16.5])[-1]
        wuark_stand = nav.safe_hop(grimtak_stand, [356.0, -4707.5, 14.5])[-1]

        stand_dists = {
            'tarshaw': round(math.dist(tarshaw_stand, TARSHAW_NPC), 3),
            'mailbox': round(math.dist(mailbox_stand, MAILBOX_OBJ), 3),
            'grimtak': round(math.dist(grimtak_stand, GRIMTAK_NPC), 3),
            'wuark': round(math.dist(wuark_stand, WUARK_NPC), 3),
        }
        for name, d in stand_dists.items():
            if d > 4.5:
                raise RuntimeError(f'{name} stand too far from target: {d}yd')

        pairs = {
            'rh_anchor_to_tarshaw': (RH_ANCHOR, tarshaw_stand),
            'tarshaw_to_rh_anchor': (tarshaw_stand, RH_ANCHOR),
            'tarshaw_to_mailbox': (tarshaw_stand, mailbox_stand),
            'rh_anchor_to_mailbox': (RH_ANCHOR, mailbox_stand),
            'mailbox_to_grimtak': (mailbox_stand, grimtak_stand),
            'grimtak_to_wuark': (grimtak_stand, wuark_stand),
            'wuark_to_rh_anchor': (wuark_stand, RH_ANCHOR),
            'grimtak_to_rh_anchor': (grimtak_stand, RH_ANCHOR),
            'mailbox_to_rh_anchor': (mailbox_stand, RH_ANCHOR),
        }
        corridors = {}
        metrics = {}
        for k, (a, b) in pairs.items():
            path = nav.safe_hop(a, b)
            path[0] = list(a)
            path[-1] = list(b)
            return_chunks([dict(zip('xyz', p)) for p in path], a, b)
            m = audit_corridor(path, spawns, factions, player_level=9)
            if m['hostile_blockers'] or m['strict_hostile_violations']:
                raise RuntimeError(f'{k} failed hostile audit: {m}')
            corridors[k] = path
            metrics[k] = {
                'pts': len(path),
                'len_yd': m['length_yd'],
                'max_5yd_slope': max_5yd_slope(path),
            }

    doc = {
        'city_id': 'durotar_razorhill',
        'map_id': 1,
        'description': (
            'Reusable Horde Warrior Razor Hill town milestone service graph '
            '(RH Anchor [285,-4835,10.31274] -> 3169 Tarshaw Jaggedscar -> '
            '143981 Mailbox -> 3881 Grimtak Food Vendor -> 3167 Wuark Repair/Sell -> RH Anchor).'
        ),
        'runner': 'scripts/mail_equip_once.py',
        'anchors': {
            'rh_anchor': RH_ANCHOR,
            'tarshaw_stand': tarshaw_stand,
            'mailbox_stand': mailbox_stand,
            'grimtak_stand': grimtak_stand,
            'wuark_stand': wuark_stand,
        },
        'stand_distances_yd': stand_dists,
        'npcs': {
            'warrior_trainer': {'entry': 3169, 'name': 'Tarshaw Jaggedscar', 'position': TARSHAW_NPC},
            'mailbox': {'entry': 143981, 'name': 'Mailbox', 'position': MAILBOX_OBJ},
            'food_vendor': {
                'entry': 3881, 'name': 'Grimtak', 'position': GRIMTAK_NPC,
                'food_items': {'lv1': 117, 'lv5': 2287, 'lv15': 3770, 'lv25': 3771},
            },
            'repair_vendor': {'entry': 3167, 'name': 'Wuark', 'position': WUARK_NPC, 'can_repair': True, 'can_sell': True},
        },
        'verified_corridors': corridors,
        'audit_metrics': metrics,
    }
    out_path = ROOT / 'data/towns/razorhill_milestones.json'
    out_path.write_text(json.dumps(doc, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'path': str(out_path), 'stand_distances_yd': stand_dists, 'metrics': metrics}, indent=2))


if __name__ == '__main__':
    main()
