"""Unit tests for scripts/leveling_ops.py."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import leveling_ops as ops
from agent_wow_run_ledger import read_ledger


class LevelingOpsTests(unittest.TestCase):
    def test_rollup_ledger_on_real_stage_18_19(self):
        ledger_path = ROOT / 'results/pure_network/run_ledger.jsonl'
        if not ledger_path.is_file():
            self.skipTest('run_ledger.jsonl missing')
        rows = read_ledger(ledger_path)
        res = ops.rollup_ledger(rows, stage_id='18_19_barrens_ne', task_type='grind')
        self.assertGreaterEqual(res['runs'], 6)
        self.assertEqual(res['totals']['deaths'], 0)
        self.assertEqual(res['totals']['safe65_passed'], res['runs'])
        self.assertTrue(res['acceptance']['same_rev_3_window_met'])
        self.assertTrue(res['acceptance']['interkill_under_120s_met'])
        self.assertFalse(res['acceptance']['cross_character_verified'])
        self.assertEqual(res['acceptance']['long_gap_gt_180s_runs'], [])

    def test_scout_clusters_non_gray_mobs_and_penalizes_elites(self):
        spawns = []
        # Cluster A: 10 safe lv16-18 beasts near (100, 100)
        for i in range(10):
            spawns.append({
                'spawn': i + 1, 'entry': 4127, 'name': 'Safe Beast', 'faction': 38,
                'type': 1, 'rank': 0, 'min': 16, 'max': 18,
                'x': 100.0 + (i % 5) * 10.0, 'y': 100.0 + (i // 5) * 10.0, 'z': 90.0,
                'respawn': 275, 'wander': 15.0,
            })
        # Cluster B: 10 same-level humanoids near (800, 800) BUT with 2 elites right inside
        for i in range(10):
            spawns.append({
                'spawn': 100 + i, 'entry': 3283, 'name': 'Camp Mob', 'faction': 47,
                'type': 7, 'rank': 0, 'min': 16, 'max': 18,
                'x': 800.0 + (i % 5) * 10.0, 'y': 800.0 + (i // 5) * 10.0, 'z': 90.0,
                'respawn': 275, 'wander': 10.0,
            })
        spawns.append({
            'spawn': 900, 'entry': 9999, 'name': 'Elite Guard', 'faction': 47,
            'type': 7, 'rank': 1, 'min': 19, 'max': 20,
            'x': 815.0, 'y': 805.0, 'z': 90.0, 'respawn': 300, 'wander': 5.0,
        })
        # Gray mob cluster (lv12 at player lv19 -> gray<=13) must be excluded.
        for i in range(10):
            spawns.append({
                'spawn': 200 + i, 'entry': 3242, 'name': 'Gray Mob', 'faction': 189,
                'type': 1, 'rank': 0, 'min': 11, 'max': 12,
                'x': 400.0 + i * 5.0, 'y': 400.0, 'z': 90.0, 'respawn': 200, 'wander': 10.0,
            })

        res = ops.scout_grinding_zones(spawns, player_level=19, anchor=[50.0, 50.0, 90.0], min_spawns=8)
        self.assertEqual(res['gray_level'], 13)
        self.assertEqual(res['eligible_spawns_total'], 20)
        self.assertEqual(len(res['candidates']), 2)
        self.assertEqual(res['candidates'][0]['entries'][0]['entry'], 4127)
        self.assertEqual(res['candidates'][0]['nearby_hazards'], 0)
        self.assertEqual(res['candidates'][1]['nearby_elites'], 1)

        beasts_only = ops.scout_grinding_zones(spawns, player_level=19, creature_types=[1], min_spawns=8)
        self.assertEqual(len(beasts_only['candidates']), 1)
        self.assertEqual(beasts_only['candidates'][0]['entries'][0]['entry'], 4127)

    def test_validate_stages_passes_current_repo(self):
        res = ops.validate_stages(root=ROOT)
        self.assertTrue(res['ok'], f"stage validation failed: {res['issues']}")
        self.assertTrue(any(s['stage_id'] == '18_19_barrens_ne' for s in res['stages']))
        self.assertTrue(any(m['spots'] >= 15 for m in res['spawn_memories']))

    def test_summarize_chain_report_on_real_chain2(self):
        summary_path = ROOT / 'results/pure_network/chain_level20_nw_chain2_20261126_summary.json'
        if not summary_path.is_file():
            self.skipTest('chain2 summary missing')
        rep = ops.summarize_chain_report('level20_nw_chain2_20261126')
        self.assertEqual(rep['state'], 'done')
        self.assertEqual(rep['segments_completed'], 11)
        self.assertEqual(rep['kills'], 151)
        self.assertEqual(rep['xp_net'], 15909)
        self.assertGreater(rep['rates']['end_to_end']['kills_per_min'], 1.3)


if __name__ == '__main__':
    unittest.main()
