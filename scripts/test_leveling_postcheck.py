"""Unit tests for scripts/leveling_postcheck.py."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import leveling_postcheck as pc


def _clean_report(**overrides):
    base = {
        'run': 'seg_1',
        'char_guid': '9',
        'stage_id': '18_19_barrens_ne',
        'started': 1000.0,
        'field_start': 1140.0,
        'field_end': 2580.0,
        'finished': 2800.0,
        'initial': {'level': 18, 'xp': 9000, 'next_xp': 17800, 'health': 408},
        'final': {'level': 18, 'xp': 12000, 'next_xp': 17800, 'health': 408},
        'kills': 2,
        'safe65': True,
        'field_stop': None,
        'error': None,
        'return_error': None,
        'session_ending': {'closed_after': 'logout', 'transport_closed': True},
        'units': [
            {'guid': 'm1', 'terminal': 'dead', 'started_at': 1200.0, 'finished_at': 1215.0, 'duration': 15.0,
             'before': {'level': 18, 'xp': 9000, 'health': 408}, 'after': {'level': 18, 'xp': 10500, 'health': 350}},
            {'guid': 'm2', 'terminal': 'dead', 'started_at': 1350.0, 'finished_at': 1365.0, 'duration': 15.0,
             'before': {'level': 18, 'xp': 10500, 'health': 408}, 'after': {'level': 18, 'xp': 12000, 'health': 340}},
        ],
        'moves': [
            {'phase': 'search', 'cursor': 100, 'epoch': 1250.0},
            {'phase': 'approach', 'cursor': 110, 'epoch': 1340.0},
        ],
        'contact_attempts': [{'cursor': 105, 'branch': 'retry_contact'}],
        'patrol_attempts': [{'cursor': 102, 'status': 'arrived'}],
        'pauses': [{'reason': 'neighbor_risk_rejected', 'epoch': 1280.0}],
    }
    base.update(overrides)
    return base


def _clean_spec():
    return {
        'stage_id': '18_19_barrens_ne',
        'start_level': 18,
        'stop_level': 19,
        'min_start_health': 350,
        'min_durability_ratio': 0.30,
        'base': {'login_anchor': [55.2058, -2695.69, 92.3308]},
    }


def _clean_db(**overrides):
    base = {
        'epoch': 2805.0,
        'char_guid': '9',
        'level': 18,
        'xp': 12000,
        'health': 408,
        'online': 0,
        'flags': 0,
        'position': [55.2058, -2695.69, 92.3308],
        'durability_ratio': 0.90,
    }
    base.update(overrides)
    return base


class PostcheckVerdictTests(unittest.TestCase):
    def test_wrong_character_save_cannot_verify_offline(self):
        verdict = pc.evaluate_postcheck(_clean_report(char_guid='42'), spec=_clean_spec(), db=_clean_db(),
                                        expected_char_guid='42')
        self.assertEqual(verdict['decision'], 'stop_fault')
        self.assertFalse(verdict['safe_offline'])
        self.assertIn('db_character_guid_mismatch:9!=42', verdict['faults'])

    def test_jadefire_response_success_still_requires_safe_offline(self):
        stage = '54_56_felwood_jadefire_run'
        profile = 'mixed_arms_burst'
        spec = {**_clean_spec(), 'stage_id': stage, 'jadefire_three_response': {'profiles': [profile]}}
        rep = _clean_report(stage_id=stage, field_stop='three_killed',
                            jadefire_three_response={'profile': profile, 'status': 'three_killed'})
        self.assertEqual(pc.evaluate_postcheck(rep, spec=spec, db=_clean_db())['decision'], 'ready')
        self.assertEqual(pc.evaluate_postcheck(rep, spec=spec, db=_clean_db(online=1))['decision'], 'stop_fault')
        spec['jadefire_three_response'] = {'profiles': ['double_betrayer_retreat']}
        self.assertEqual(pc.evaluate_postcheck(rep, spec=spec, db=_clean_db())['decision'], 'stop_fault')

    def test_clean_ready_verdict_and_long_gap_attribution(self):
        rep = _clean_report()
        verdict = pc.evaluate_postcheck(
            rep, spec=_clean_spec(), db=_clean_db(), active_processes=[],
            expected_run_id='seg_1', expected_char_guid='9',
        )
        self.assertEqual(verdict['decision'], 'ready')
        self.assertTrue(verdict['safe_offline'])
        self.assertEqual(verdict['faults'], [])

        gaps = pc.attribute_long_gaps(rep, threshold_seconds=120.0)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]['gap_seconds'], 150.0)
        self.assertEqual(gaps[0]['contact_stops'], {'retry_contact': 1})
        self.assertEqual(gaps[0]['pauses'], {'neighbor_risk_rejected': 1})

    def test_done_verdict_on_stop_level_and_post_stop_attack_fault(self):
        rep = _clean_report(field_stop='stop_level_reached')
        db_19 = _clean_db(level=19, xp=33, health=433)
        clean_pkt = {
            'decode_errors': 0,
            'player_zero_hp_sequences': [],
            'player_ghost_sequences': [],
            'post_stop_level_attack_starts': [],
            'distinct_hp0_targets': 2,
            'capture_complete': False,
        }
        v_done = pc.evaluate_postcheck(rep, spec=_clean_spec(), packet_audit=clean_pkt, db=db_19, active_processes=[])
        self.assertEqual(v_done['decision'], 'done')

        bad_pkt = {**clean_pkt, 'post_stop_level_attack_starts': [{'sequence': 5200, 'target_guid': 'm99'}]}
        v_bad = pc.evaluate_postcheck(rep, spec=_clean_spec(), packet_audit=bad_pkt, db=db_19, active_processes=[])
        self.assertEqual(v_bad['decision'], 'stop_fault')
        self.assertTrue(any('post_stop_level_attack_start' in f for f in v_bad['faults']))

    def test_repair_needed_graceful_signal_and_safety_faults(self):
        rep = _clean_report()
        v_rep = pc.evaluate_postcheck(rep, spec=_clean_spec(), db=_clean_db(durability_ratio=0.25), active_processes=[])
        self.assertEqual(v_rep['decision'], 'repair_needed')
        self.assertTrue(v_rep['safe_offline'])

        rep_sig = _clean_report(field_stop='graceful_stop_signal:2')
        v_sig = pc.evaluate_postcheck(rep_sig, spec=_clean_spec(), db=_clean_db(), active_processes=[])
        self.assertEqual(v_sig['decision'], 'stopped_by_signal')

        v_online = pc.evaluate_postcheck(rep, spec=_clean_spec(), db=_clean_db(online=1), active_processes=[])
        self.assertEqual(v_online['decision'], 'stop_fault')
        self.assertFalse(v_online['safe_offline'])

        v_proc = pc.evaluate_postcheck(rep, spec=_clean_spec(), db=_clean_db(), active_processes=[{'pid': 123, 'args': 'agent-wow-cli'}])
        self.assertEqual(v_proc['decision'], 'stop_fault')
        self.assertFalse(v_proc['safe_offline'])

        v_stale = pc.evaluate_postcheck(rep, spec=_clean_spec(), db=_clean_db(epoch=2000.0), active_processes=[])
        self.assertEqual(v_stale['decision'], 'stop_fault')
        self.assertTrue(any('db_stale' in f for f in v_stale['faults']))

        v_anchor = pc.evaluate_postcheck(rep, spec=_clean_spec(), db=_clean_db(position=[700.0, -2581.0, 91.4]), active_processes=[])
        self.assertEqual(v_anchor['decision'], 'stop_fault')
        self.assertTrue(any('db_anchor_mismatch' in f for f in v_anchor['faults']))

    def test_real_r15_report_and_packets_offline_audit(self):
        r15 = ROOT / 'results/pure_network/trial_level19_ne_longstay_20261126_r15.json'
        pkt = ROOT / 'results/pure_network/agent_wow_bridge_level19_ne_longstay_20261126_r15.packets.json'
        if not (r15.is_file() and pkt.is_file()):
            self.skipTest('r15 fixtures missing')
        res = pc.run_postcheck(
            'level19_ne_longstay_20261126_r15',
            plan_path=ROOT / 'data/stages/18_19_barrens_ne.json',
            offline=True,
        )
        self.assertEqual(res['verdict']['decision'], 'done')
        self.assertEqual(res['summary']['kills'], 36)
        self.assertEqual(res['summary']['gray_kills'], 0)
        self.assertEqual(res['summary']['xp_net'], 3183)
        pa = res['packet_audit']
        self.assertEqual(pa['packet_count'], 5493)
        self.assertFalse(pa['capture_complete'])
        self.assertEqual(pa['distinct_hp0_targets'], 36)
        self.assertEqual(pa['min_captured_health'], 238)
        self.assertEqual(pa['first_stop_level_sequence'], 5114)
        self.assertEqual(pa['post_stop_level_attack_starts'], [])
        self.assertEqual(pa['decode_errors'], 0)

    def test_relay_settlement_checks_goal_anchor_not_login_anchor(self):
        report = {
            'run': 'relay_test', 'char_guid': '9', 'stage_id': 'relay_stage',
            'started': 100.0, 'finished': 200.0, 'safe65': True,
            'field_stop': 'survey terminal',
            'settled_at': [787.0, -1819.0, 91.90552], 'kills': 0,
            'initial': {'level': 19, 'xp': 33}, 'final': {'level': 19, 'xp': 33},
            'session_ending': {'closed_after': 'logout', 'transport_closed': True},
            'moves': [], 'units': [], 'waits': [], 'nav': [], 'locks': [],
        }
        spec = {
            'start_level': 19, 'stop_level': 20, 'survey_only': True, 'settle_at_survey_goal': True,
            'min_start_health': 350, 'min_durability_ratio': 0.3,
            'base': {'login_anchor': [55.2, -2695.7, 92.3], 'goal': [787.0, -1819.0, 91.90552]},
        }
        db = {
            'epoch': 205.0, 'char_guid': '9', 'level': 19, 'xp': 33, 'health': 433, 'online': 0,
            'flags': 0, 'durability_ratio': 0.95, 'position': [787.0, -1819.0, 91.90552],
        }
        verdict = pc.evaluate_postcheck(report, spec=spec, db=db, active_processes=[])
        self.assertEqual(verdict['decision'], 'done')
        self.assertTrue(verdict['safe_offline'])
        self.assertLessEqual(verdict['anchor_distance'], 0.01)

    def test_unsafe_hold_clean_retreat_is_retryable_ready(self):
        report = {
            'run': 'hold_test', 'char_guid': '9', 'stage_id': '19_20_barrens_nw',
            'started': 100.0, 'finished': 900.0, 'safe65': True,
            'field_stop': 'unsafe hold', 'kills': 21,
            'initial': {'level': 19, 'xp': 1187}, 'final': {'level': 19, 'xp': 3398},
            'session_ending': {'closed_after': 'logout', 'transport_closed': True},
            'moves': [], 'units': [], 'waits': [], 'nav': [], 'locks': [],
        }
        spec = {
            'start_level': 19, 'stop_level': 20,
            'min_start_health': 350, 'min_durability_ratio': 0.3,
            'base': {'login_anchor': [787.0, -1819.0, 91.90552], 'goal': [710.0, -1820.0, 91.89944]},
        }
        db = {
            'epoch': 905.0, 'char_guid': '9', 'level': 19, 'xp': 3398, 'health': 433, 'online': 0,
            'flags': 0, 'durability_ratio': 0.90, 'position': [787.0, -1819.0, 91.90552],
        }
        verdict = pc.evaluate_postcheck(report, spec=spec, db=db, active_processes=[])
        self.assertEqual(verdict['decision'], 'ready')
        self.assertTrue(verdict['safe_offline'])
        self.assertEqual(verdict['faults'], [])

    def test_combat_recovery_retreat_retryable_and_long_gap_resume_attribution(self):
        report = {
            'run': 'resume_test', 'char_guid': '9', 'stage_id': '19_20_barrens_nw',
            'started': 100.0, 'field_start': 130.0, 'field_end': 730.0, 'finished': 860.0, 'safe65': True,
            'field_stop': 'combat_recovery_retreat', 'kills': 2,
            'initial': {'level': 19, 'xp': 1000}, 'final': {'level': 19, 'xp': 1210},
            'session_ending': {'closed_after': 'logout', 'transport_closed': True},
            'moves': [{'phase': 'recovery', 'epoch': 210.0, 'cursor': 50}],
            'units': [
                {'guid': 'm1', 'terminal': 'dead', 'started_at': 180.0, 'finished_at': 195.0, 'duration': 15.0,
                 'before': {'level': 19, 'xp': 1000, 'health': 433}, 'after': {'level': 19, 'xp': 1105, 'health': 350}},
                {'guid': 'm2', 'terminal': 'dead', 'started_at': 330.0, 'finished_at': 345.0, 'duration': 15.0,
                 'before': {'level': 19, 'xp': 1105, 'health': 433}, 'after': {'level': 19, 'xp': 1210, 'health': 320}},
            ],
            'session_resumes': [
                {'epoch': 205.0, 'status': 'resumed', 'reason': 'combat_recovery_retreat', 'total_seconds': 72.5},
            ],
            'waits': [], 'nav': [], 'locks': [],
        }
        spec = {
            'start_level': 19, 'stop_level': 20,
            'min_start_health': 350, 'min_durability_ratio': 0.3,
            'base': {'login_anchor': [787.0, -1819.0, 91.90552], 'goal': [710.0, -1820.0, 91.89944]},
        }
        db = {
            'epoch': 865.0, 'char_guid': '9', 'level': 19, 'xp': 1210, 'health': 459, 'online': 0,
            'flags': 0, 'durability_ratio': 0.80, 'position': [787.0, -1819.0, 91.90552],
        }
        verdict = pc.evaluate_postcheck(report, spec=spec, db=db, active_processes=[])
        self.assertEqual(verdict['decision'], 'ready')
        self.assertEqual(verdict['faults'], [])
        diag = pc.summarize_diagnostics(report, long_gap_seconds=120.0)
        self.assertEqual(len(diag['long_gaps']), 1)
        self.assertEqual(diag['long_gaps'][0]['session_resumes'], {'resumed:combat_recovery_retreat': 1})
        self.assertEqual(diag['summary']['resume_count'], 1)
        self.assertEqual(diag['summary']['resume_s'], 72.5)

    def test_bounds_expansion_diagnostics_and_ledger_fields(self):
        report = {
            'run': 'bexp_diag_test', 'char_guid': '9', 'stage_id': '23_24_barrens_south',
            'started': 100.0, 'field_start': 130.0, 'field_end': 730.0, 'finished': 860.0, 'safe65': True,
            'trial_config': {'bounds_expansion': True, 'dynamic_patrol': True},
            'bounds_expansion': {
                'active_rects': [[-2615, -2445, -2065, -1675], [-2720, -2535, -2125, -1995]],
                'events': [{
                    'tier': 1, 'zone_id': 'east_south_pocket', 'reason': 'visible_mob_in_expansion_zone',
                    'dry_seconds': 24.5, 'dry_search_steps': 2, 'visible_in_zone_count': 2,
                    'active_spots': 19, 'seeded_spawns': 7,
                }],
            },
            'initial': {'level': 23, 'xp': 1000}, 'final': {'level': 23, 'xp': 2200},
            'moves': [], 'units': [], 'waits': [], 'nav': [], 'locks': [],
        }
        diag = pc.summarize_diagnostics(report)
        self.assertEqual(diag['summary']['bounds_expansion_count'], 1)
        self.assertEqual(diag['summary']['bounds_expansion_zones'], ['east_south_pocket'])
        self.assertTrue(diag['bounds_expansion']['enabled'])
        self.assertEqual(diag['bounds_expansion']['active_rects'], 2)
        self.assertEqual(diag['bounds_expansion']['events'][0]['seeded_spawns'], 7)

    def test_bag_full_economy_return_is_retryable_ready(self):
        self.assertIn('bag_full_economy_return', pc.RETRYABLE_FIELD_STOPS)
        self.assertIn('consumables_exhausted', pc.RETRYABLE_FIELD_STOPS)
        report = {
            'run': 'bag_full_eco_test', 'char_guid': '9', 'stage_id': '48_51_azshara_bearshead_ne',
            'started': 100.0, 'field_start': 140.0, 'field_end': 900.0, 'finished': 1040.0, 'safe65': True,
            'field_stop': 'bag_full_economy_return', 'kills': 35,
            'trial_config': {'bag_full_policy': 'economy', 'auto_loot': True, 'auto_town_service': True},
            'initial': {'level': 50, 'xp': 1000}, 'final': {'level': 50, 'xp': 19500},
            'session_ending': {'closed_after': 'logout', 'transport_closed': True},
            'town_service': {'status': 'completed', 'sales': [{'entry': 1234, 'count': 5}], 'returned_to_anchor': True},
            'moves': [], 'units': [], 'waits': [], 'nav': [], 'locks': [],
        }
        spec = {
            'start_level': 48, 'stop_level': 51,
            'min_start_health': 1250, 'min_durability_ratio': 0.3,
            'base': {'login_anchor': [3598.0, -4395.0, 115.33008], 'goal': [3848.0, -5145.0, 135.75999]},
        }
        db = {
            'epoch': 1045.0, 'char_guid': '9', 'level': 50, 'xp': 19500, 'health': 3000, 'online': 0,
            'flags': 0, 'durability_ratio': 1.0, 'position': [3598.0, -4395.0, 115.33008],
        }
        verdict = pc.evaluate_postcheck(report, spec=spec, db=db, active_processes=[])
        self.assertEqual(verdict['decision'], 'ready')
        self.assertTrue(verdict['safe_offline'])
        self.assertEqual(verdict['faults'], [])


if __name__ == '__main__':
    unittest.main()
