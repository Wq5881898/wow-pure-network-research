"""Unit tests for scripts/agent_wow_run_ledger.py."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import agent_wow_run_ledger as ledger


class RunLedgerTests(unittest.TestCase):
    def test_summarize_real_r10_report(self):
        r10_path = ROOT / 'results/pure_network/trial_level19_ne_warrior_combat_20261125_r10.json'
        if not r10_path.is_file():
            self.skipTest('r10 fixture missing')
        report = json.loads(r10_path.read_text(encoding='utf-8'))
        row = ledger.summarize_trial_report(report, stage_id='18_19_barrens_ne', git_rev='fixture')
        self.assertEqual(row['run_id'], 'level19_ne_warrior_combat_20261125_r10')
        self.assertEqual(row['stage_id'], '18_19_barrens_ne')
        self.assertEqual(row['kills'], 20)
        self.assertEqual(row['gray_kills'], 2)
        self.assertEqual(row['effective_kills'], 18)
        self.assertEqual(row['xp_net'], 1614)
        self.assertEqual(row['min_hp'], 232)
        self.assertTrue(row['safe65'])
        self.assertEqual(row['failure_tag'], 'clean')
        self.assertAlmostEqual(row['wall_s'], 984.0, delta=0.5)
        self.assertAlmostEqual(row['field_s'], 600.68, delta=0.2)
        self.assertGreater(row['overhead_ratio'], 0.35)
        self.assertEqual(row['nav_queries'], 108)

    def test_level_up_xp_net_does_not_go_negative(self):
        report = {
            'run': 'synthetic_levelup',
            'char_guid': '42',
            'stage_id': '18_19_barrens_ne',
            'started': 1000.0,
            'field_start': 1100.0,
            'field_end': 1700.0,
            'finished': 1900.0,
            'initial': {'level': 18, 'xp': 17600, 'health': 408},
            'final': {'level': 19, 'xp': 45, 'health': 435},
            'safe65': True,
            'field_stop': 'stop_level_reached',
            'units': [
                {'terminal': 'dead', 'result': 'target_dead', 'started_at': 1120.0, 'finished_at': 1135.0, 'duration': 15.0,
                 'before': {'level': 18, 'xp': 17600, 'health': 408}, 'after': {'level': 18, 'xp': 17750, 'health': 350}},
                {'terminal': 'dead', 'result': 'target_dead', 'started_at': 1160.0, 'finished_at': 1175.0, 'duration': 15.0,
                 'before': {'level': 18, 'xp': 17750, 'health': 408}, 'after': {'level': 19, 'xp': 45, 'health': 435}},
            ],
            'waits': [{'seconds': 5.0}],
            'nav': [{'elapsed': 0.05}],
        }
        row = ledger.summarize_trial_report(report, git_rev='fixture')
        self.assertEqual(row['char_guid'], '42')
        self.assertEqual(row['level_start'], 18)
        self.assertEqual(row['level_end'], 19)
        self.assertEqual(row['xp_net'], 195)
        self.assertEqual(row['median_interkill_s'], 40.0)
        self.assertEqual(row['failure_tag'], 'stop_level_reached')

    def test_level_up_xp_net_includes_pre_boundary_remainder_when_next_xp_present(self):
        report = {
            'run': 'synthetic_levelup_exact',
            'char_guid': '9',
            'stage_id': '18_19_barrens_ne',
            'started': 1000.0,
            'field_start': 1100.0,
            'field_end': 1700.0,
            'finished': 1900.0,
            'initial': {'level': 18, 'xp': 14650, 'next_xp': 17800, 'health': 408},
            'final': {'level': 19, 'xp': 33, 'next_xp': 19300, 'health': 433},
            'safe65': True,
            'field_stop': 'stop_level_reached',
            'units': [
                {'terminal': 'dead', 'result': 'target_dead', 'started_at': 1120.0, 'finished_at': 1135.0, 'duration': 15.0,
                 'before': {'level': 18, 'xp': 17743, 'next_xp': 17800, 'health': 408},
                 'after': {'level': 19, 'xp': 33, 'next_xp': 19300, 'health': 433}},
            ],
        }
        row = ledger.summarize_trial_report(report, git_rev='fixture')
        self.assertEqual(row['xp_net'], 3183)

    def test_append_and_read_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'run_ledger.jsonl'
            ledger.append_ledger_row({'run_id': 'a', 'kills': 5}, ledger_path=p)
            ledger.append_ledger_row({'run_id': 'b', 'kills': 10}, ledger_path=p)
            rows = ledger.read_ledger(ledger_path=p)
            self.assertEqual([r['run_id'] for r in rows], ['a', 'b'])

    def test_resume_time_is_mutually_exclusive_in_field_ledger(self):
        report = {
            'run': 'resume_ledger',
            'started': 100.0, 'field_start': 130.0, 'field_end': 730.0, 'finished': 860.0,
            'initial': {'level': 19, 'xp': 1000}, 'final': {'level': 19, 'xp': 1210},
            'units': [{'terminal': 'dead', 'started_at': 150.0, 'finished_at': 165.0, 'duration': 15.0,
                       'before': {'level': 19, 'xp': 1000, 'health': 433},
                       'after': {'level': 19, 'xp': 1210, 'health': 320}}],
            'waits': [{'seconds': 10.0}],
            'nav': [{'elapsed': 5.0}],
            'session_resumes': [{'status': 'resumed', 'total_seconds': 70.0}],
        }
        row = ledger.summarize_trial_report(report, git_rev='fixture')
        self.assertEqual(row['resume_count'], 1)
        self.assertEqual(row['resume_s'], 70.0)
        self.assertEqual(row['move_other_s'], 500.0)  # 600 - 15 - 10 - 5 - 70


if __name__ == '__main__':
    unittest.main()
