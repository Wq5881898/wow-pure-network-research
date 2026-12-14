"""Unit tests for generic offline relay builder."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import build_relay_auto as bra


class FakeNav:
    def __init__(self, fail_once=False):
        self.fail_once = fail_once
        self.calls = 0

    def query(self, a, b):
        self.calls += 1
        if self.fail_once and self.calls == 1:
            raise RuntimeError('detour nav rejected: surface walk left planned corridor')
        return [list(a), [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2, (a[2] + b[2]) / 2], list(b)]

    def safe_hop(self, a, b, depth=0, max_depth=3):
        return bra.ResidentNav.safe_hop(self, a, b, depth=depth, max_depth=max_depth)

    def chain(self, start, targets):
        return bra.ResidentNav.chain(self, start, targets)

    def close(self):
        pass


class BuildRelayAutoTest(unittest.TestCase):
    def test_dual_tier_audit_separates_hostile_and_neutral(self):
        path = [[0.0, 0.0, 10.0], [50.0, 0.0, 10.0], [100.0, 0.0, 10.0]]
        factions = {
            48: (48, 0, 0, 0, 0, 1, 0, 0, 0, 0),   # hostile bit 1 set
            189: (189, 0, 0, 0, 0, 0, 0, 0, 0, 0), # neutral
        }
        spawns = [
            {'spawn': 1, 'entry': 3242, 'name': 'Neutral Zhevra', 'faction': 189, 'type': 1,
             'rank': 0, 'min': 13, 'max': 14, 'x': 50.0, 'y': 5.0, 'z': 10.0, 'wander': 5.0},
            {'spawn': 2, 'entry': 3255, 'name': 'Hostile Raptor', 'faction': 48, 'type': 1,
             'rank': 0, 'min': 13, 'max': 15, 'x': 50.0, 'y': 60.0, 'z': 10.0, 'wander': 5.0},
        ]
        m = bra.audit_corridor(path, spawns, factions, player_level=13)
        self.assertEqual(m['hostile_blockers'], 0)
        self.assertEqual(m['strict_hostile_violations'], [])
        self.assertEqual(m['neutral_overlaps'], 1)
        self.assertEqual(m['min_hostile_margin_yd'], 25.0)

    def test_safe_hop_subdivides_and_recovers(self):
        nav = FakeNav(fail_once=True)
        pts = nav.safe_hop([0.0, 0.0, 0.0], [20.0, 0.0, 0.0])
        self.assertEqual(pts[0], [0.0, 0.0, 0.0])
        self.assertEqual(pts[-1], [20.0, 0.0, 0.0])
        self.assertGreaterEqual(len(pts), 4)

    def test_build_relay_spec_rejects_hostile_violation(self):
        nav = FakeNav()
        factions = {48: (48, 0, 0, 0, 0, 1, 0, 0, 0, 0)}
        spawns = [
            {'spawn': 99, 'entry': 3255, 'name': 'Hostile Raptor', 'faction': 48, 'type': 1,
             'rank': 0, 'min': 13, 'max': 15, 'x': 25.0, 'y': 10.0, 'z': 10.0, 'wander': 5.0},
        ]
        with self.assertRaises(ValueError):
            bra.build_relay_spec(
                stage_id='test_relay',
                area='test',
                map_id=1,
                start=[0.0, 0.0, 10.0],
                goal=[50.0, 0.0, 10.0],
                via=[],
                start_level=13,
                stop_level=15,
                nav=nav,
                spawns=spawns,
                factions=factions,
            )


    def test_kurall_north_lv13_plan_route_unblocked(self):
        import json
        import leveling_bootstrap as lb
        manifest = json.loads(lb.MANIFEST.read_text(encoding='utf-8'))
        db = {
            'char_guid': '42', 'level': 13, 'xp': 0, 'race': 2, 'class_id': 1,
            'map': 1, 'health': 320, 'flags': 32, 'online': 0, 'durability_ratio': 0.95,
            'position': [55.2058, -2695.68994, 92.33078],
        }
        plan = lb.plan_route(manifest, db, char_guid=42)
        self.assertEqual(plan['blockers'], [])
        self.assertEqual(plan['stage'], 'data/stages/13_15_barrens_kurall_north.json')
        self.assertEqual(plan['anchor_distance'], 0.0)


if __name__ == '__main__':
    unittest.main()
