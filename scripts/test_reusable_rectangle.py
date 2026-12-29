"""Tests for reusable, zero-.cache-dependency rectangle worker, session, and stage assets."""
import ast
import json
import math
import sys
import types
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import agent_wow_db_gate as db_gate
import agent_wow_observed_nav as obs_nav
import agent_wow_rectangle_worker as worker
import agent_wow_session as session

PROMOTED_MODULES = [
    'scripts/leveling_rectangle.py',
    'scripts/leveling_postcheck.py',
    'scripts/leveling_chain.py',
    'scripts/leveling_ops.py',
    'scripts/agent_wow_rectangle_worker.py',
    'scripts/agent_wow_db_gate.py',
    'scripts/agent_wow_run_ledger.py',
    'scripts/agent_wow_accepted_escape.py',
    'scripts/agent_wow_direct_escape.py',
    'scripts/agent_wow_field_guard.py',
    'scripts/agent_wow_neighbor_policy.py',
    'scripts/agent_wow_intercept.py',
    'scripts/agent_wow_surface_plan.py',
    'scripts/agent_wow_town_service.py',
]

FORBIDDEN_CACHE_IMPORTS = {
    'rectangle18_worker',
    'rectangle18_east_plan',
    'rectangle18_intercept',
    'accepted_escape',
    'diverse18_direct',
    'exit18_direct',
    'field_movement_guard',
    'ne18_policy',
    'review3255_policy',
    'region_field_trial_policy',
    'chain_database',
}


class ReusableRectangleTests(unittest.TestCase):
    def test_promoted_modules_have_zero_cache_python_imports(self):
        for rel in PROMOTED_MODULES:
            tree = ast.parse((ROOT / rel).read_text(encoding='utf-8'))
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split('.')[0])
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split('.')[0])
            leaked = imported & FORBIDDEN_CACHE_IMPORTS
            self.assertEqual(leaked, set(), f'{rel} still imports .cache modules: {leaked}')

    def test_stage_asset_is_self_contained_and_valid(self):
        stage_path = ROOT / 'data/stages/18_19_barrens_ne.json'
        self.assertTrue(stage_path.is_file())
        raw_text = stage_path.read_text(encoding='utf-8')
        self.assertNotIn('.cache/', raw_text)
        stage = json.loads(raw_text)
        self.assertEqual(stage['stage_id'], '18_19_barrens_ne')
        self.assertEqual((stage['start_level'], stage['stop_level']), (18, 19))
        self.assertTrue((ROOT / stage['world_rows_file']).is_file())
        self.assertGreater(len(stage['base']['out']), 10)
        self.assertGreater(len(stage['base']['back']), 10)

    def test_level_band_generalization_and_stop_level_readiness(self):
        plan_18_19 = {'start_level': 18, 'stop_level': 19}
        self.assertTrue(worker.level_in_stage(18, plan_18_19))
        self.assertFalse(worker.level_in_stage(19, plan_18_19))
        self.assertTrue(worker.level_at_or_in_stage(19, plan_18_19))
        self.assertFalse(worker.level_at_or_in_stage(20, plan_18_19))

        plan_20_25 = {'start_level': 20, 'stop_level': 25}
        self.assertFalse(worker.level_in_stage(19, plan_20_25))
        self.assertTrue(worker.level_in_stage(20, plan_20_25))
        self.assertTrue(worker.level_in_stage(24, plan_20_25))
        self.assertFalse(worker.level_in_stage(25, plan_20_25))
        self.assertTrue(worker.level_at_or_in_stage(25, plan_20_25))

    def test_non_default_char_guid_propagates_to_worker_session_and_nav(self):
        ls = session.LiveSession('test_run', char_guid='42')
        self.assertEqual(ls.char_guid, '42')

        # ObservedNav must check active_attackers against backend.self_guid, not hardcoded '9'.
        state = {
            'self': {'health': 500, 'max_health': 500, 'ghost': False, 'in_combat': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [
                {'guid': 'mob1', 'type_id': 3, 'health': 200},
            ],
            'event_log': [
                {'kind': 'attack_start', 'attack': {'attacker_guid': 'mob1', 'target_guid': '9'}},
            ],
        }
        backend42 = types.SimpleNamespace(drain=lambda: state, cursor=1, self_guid='42')
        nav42 = obs_nav.ObservedNav(backend42, '/bin/true', '/tmp', lambda r: None)
        # Mob attacking GUID '9' must NOT interrupt GUID '42'.
        self.assertEqual(nav42.checkpoint(), state)

        # Mob attacking GUID '42' MUST interrupt GUID '42'.
        state['event_log'].append({'kind': 'attack_start', 'attack': {'attacker_guid': 'mob1', 'target_guid': '42'}})
        with self.assertRaises(obs_nav.PlanningYield):
            nav42.checkpoint()

    def test_scan_candidates_uses_configured_char_guid_and_live_gray_filter(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_42', ROOT / 'data/stages/18_19_barrens_ne.json', char_guid='42')
        worker.P['skip_gray_mobs'] = True
        self.assertEqual(worker.current_char_guid(), '42')

        here = [700.0, -2581.0, 91.4]
        mob_gray = {
            'guid': 'm_gray', 'entry': 3248, 'rank': 0, 'level': 12, 'health': 200,
            'in_combat': False, 'target_guid': None,
            'movement': {'position_xyzo': [705.0, -2581.0, 91.4, 0.0]},
        }
        mob_busy_other = {
            'guid': 'm_busy', 'entry': 3248, 'rank': 0, 'level': 16, 'health': 300,
            'in_combat': True, 'target_guid': '9',
            'movement': {'position_xyzo': [706.0, -2581.0, 91.4, 0.0]},
        }
        mob_self = {
            'guid': 'm_ok', 'entry': 3248, 'rank': 0, 'level': 16, 'health': 300,
            'in_combat': True, 'target_guid': '42',
            'movement': {'position_xyzo': [708.0, -2581.0, 91.4, 0.0]},
        }
        state = {
            'self': {'level': 18},
            'visible_objects': [mob_gray, mob_busy_other, mob_self],
        }
        view = worker.scan_candidates(state, here, 0, set(), {}, 0)
        self.assertEqual([o['guid'] for _, o, _, _ in view], ['m_ok'])

    def test_db_gate_rejects_non_numeric_guid(self):
        with self.assertRaises(ValueError):
            db_gate.query_character_state('9; DROP TABLE characters;')

    def test_refresh_guard_stops_on_stop_level_for_any_stage(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_stage', ROOT / 'data/stages/18_19_barrens_ne.json', char_guid='42')
        worker.P['start_level'] = 20
        worker.P['stop_level'] = 22
        state = {
            'self': {'level': 22, 'health': 600, 'max_health': 600, 'in_combat': True, 'ghost': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [
                {'guid': 't1', 'health': 100, 'max_health': 400, 'movement': {'position_xyzo': [700, -2581, 91.4, 0]}},
            ],
        }
        proof = types.SimpleNamespace(terminal='alive', recovery_required=False, reasons=())
        stopped, _ = worker.evaluate_refresh_guard(
            state, 't1', proof, 0, 100.0, 10.0, 100, True, lambda s, g: True, 5,
        )
        self.assertIsNotNone(stopped)
        self.assertEqual(stopped[0], 'refresh_level_changed')

    def test_reviewed_4127_hyena_allows_distant_and_blocks_close_aggro_or_assist(self):
        from agent_wow_neighbor_policy import evaluate
        rows = {4127: {'entry': 4127, 'faction': 38, 'type': 1, 'rank': 0}}
        here = [687.22, -2676.02, 94.35]
        target = {'guid': 't1', 'entry': 4127, 'position': [683.63, -2675.30, 94.28]}
        # Exact r12 geometry: lv16 hyena 31.75yd from player, 28.40yd from target -> safe
        far = {'guid': 'n_far', 'type_id': 3, 'entry': 4127, 'level': 16, 'rank': 0, 'health': 350,
               'movement': {'position_xyzo': [660.95, -2658.20, 93.91, 0.0]}}
        # Close same-faction hyena 11yd from target -> blocked (<13yd assist margin)
        close_assist = {'guid': 'n_assist', 'type_id': 3, 'entry': 4127, 'level': 15, 'rank': 0, 'health': 330,
                        'movement': {'position_xyzo': [673.0, -2675.30, 94.28, 0.0]}}
        # Close to player (17yd < 16+3=19yd aggro+margin) -> blocked
        close_aggro = {'guid': 'n_aggro', 'type_id': 3, 'entry': 4127, 'level': 16, 'rank': 0, 'health': 350,
                       'movement': {'position_xyzo': [704.0, -2676.02, 94.35, 0.0]}}
        state = {'self': {'level': 18}, 'visible_objects': [far, close_assist, close_aggro]}
        recs = {r['neighbor']: r for r in evaluate(state, target, here, 0, rows, set(), True)}
        self.assertFalse(recs['n_far']['blocked'])
        self.assertTrue(recs['n_assist']['blocked'])
        self.assertTrue(recs['n_aggro']['blocked'])

    def test_snapshot_state_isolates_live_fields_without_deep_copying_history(self):
        from agent_wow_combat_control import _snapshot_state
        old_ev = {'sequence': 1, 'kind': 'attack_start'}
        src = {
            'self': {'health': 300, 'in_combat': True},
            'visible_objects': [{'guid': 't1', 'health': 187}],
            'event_log': [old_ev],
            'motions': [{'source_sequence': 1}],
            'errors': [],
            'transport_poll': {'caught_up': True},
        }
        snap = _snapshot_state(src)
        src['self']['health'] = 100
        src['visible_objects'][0]['health'] = 0
        src['event_log'].append({'sequence': 2, 'kind': 'attack_stop'})
        src['errors'].append('late_err')
        self.assertEqual(snap['self']['health'], 300)
        self.assertEqual(snap['visible_objects'][0]['health'], 187)
        self.assertEqual(len(snap['event_log']), 1)
        self.assertEqual(snap['errors'], [])
        # Historical event dict is shared by reference rather than deep-copied.
        self.assertIs(snap['event_log'][0], old_ev)

    def test_combat_outcome_observe_fast_on_large_event_log(self):
        import time
        from agent_wow_combat_outcome import CombatOutcome
        events = [{'sequence': i, 'kind': 0, 'guid': 'other', 'fields': {'24': 100}} for i in range(1, 4000)]
        events.append({'sequence': 4000, 'kind': 0, 'guid': 't1', 'fields': {'24': 0}})
        state = {
            'session_id': 's1', 'packets': 4000, 'errors': [],
            'transport_poll': {'caught_up': True},
            'self': {'guid': '9', 'health': 350, 'ghost': False},
            'visible_objects': [{'guid': 't1', 'health': 0, 'health_transmitted': True}],
            'event_log': events,
        }
        t0 = time.perf_counter()
        out = CombatOutcome('s1', 't1', 3990).observe(state)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertEqual(out.terminal, 'dead')
        self.assertLess(elapsed_ms, 50.0)

    def test_contact_gate_min_health_ratio_allows_hp_advantage_defend_below_70pct(self):
        b = object.__new__(session.PureNetworkBackend)
        b.self_guid = '9'
        b.submitted_position = [758.5, -2520.3, 92.0]
        b.current_position = None
        b.observed_position = None
        b.packets = [{'sequence': 5000, 'monotonic_ms': 1000.0}]
        b.stream_now = lambda: 1000.0
        target = {'guid': 'm1', 'type_id': 3, 'health': 150, 'movement': {'position_xyzo': [756.6, -2518.3, 92.0, 0.0]}}
        b.target = target
        def make_state(hp, ghost=False):
            return {
                'self': {'guid': '9', 'health': hp, 'max_health': 408, 'ghost': ghost, 'in_combat': True},
                'visible_objects': [target],
                'event_log': [{'sequence': 5000, 'kind': 'attack_start', 'attack': {'attacker_guid': 'm1', 'target_guid': '9'}}],
                'transport_poll': {'caught_up': True, 'polled_at_monotonic': 0.0},
            }
        # 265 / 408 = 64.9%: rejected by default 0.7 ratio, accepted when caller enforces HP advantage (0.0)
        b.drain = lambda: make_state(265)
        self.assertFalse(b._contact_gate(seconds=0)['ready'])
        self.assertEqual(b._contact_gate(seconds=0)['reason'], 'unsafe contact health')
        self.assertTrue(b._contact_gate(seconds=0, min_health_ratio=0.0)['ready'])
        # Dead/ghost still rejected even with min_health_ratio=0.0
        b.drain = lambda: make_state(0)
        self.assertFalse(b._contact_gate(seconds=0, min_health_ratio=0.0)['ready'])
        b.drain = lambda: make_state(265, ghost=True)
        self.assertFalse(b._contact_gate(seconds=0, min_health_ratio=0.0)['ready'])

    def test_evaluate_recovery_incoming_healthy_lower_level_vs_injured_or_multi(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_inc', ROOT / 'data/stages/18_19_barrens_ne.json', char_guid='9')
        here = [721.86, -2665.95, 91.98]
        escape = {'origin': list(here), 'points': [list(here)]}
        def make_state(self_hp, mobs):
            vis = []
            evs = []
            for idx, (guid, lv, hp) in enumerate(mobs, 1):
                vis.append({'guid': guid, 'type_id': 3, 'entry': 4127, 'rank': 0, 'level': lv,
                            'health': hp, 'max_health': hp,
                            'movement': {'position_xyzo': [723.0, -2665.95, 91.98, 0.0]}})
                evs.append({'sequence': idx, 'kind': 'attack_start',
                            'attack': {'attacker_guid': guid, 'target_guid': '9'}})
            return {
                'self': {'guid': '9', 'level': 18, 'health': self_hp, 'max_health': 408, 'ghost': False, 'in_combat': True},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': vis,
                'event_log': evs,
            }
        # Exact r14 cursor 2923: 311/408 (76.2%) vs single lv16 hyena (356 HP) -> engage
        dec, det = worker.evaluate_recovery_incoming(make_state(311, [('m1', 16, 356)]), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'engage')
        self.assertEqual(det['reason'], 'healthy_single_lower_level_attacker')
        # 220/408 (53.9% >= 45%) vs lv16 hyena -> fight back; badly injured 160/408 (39.2% < 45%) -> retreat
        dec, det = worker.evaluate_recovery_incoming(make_state(220, [('m1', 16, 356)]), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'engage')
        dec, det = worker.evaluate_recovery_incoming(make_state(160, [('m1', 16, 356)]), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'retreat')
        self.assertEqual(det['reason'], 'self_hp_not_above_enemy')
        # Healthy 311/408 (76.2%) vs single lv17 (-1) or lv19 (+1) -> engage
        dec, _ = worker.evaluate_recovery_incoming(make_state(311, [('m1', 17, 380)]), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'engage')
        dec, _ = worker.evaluate_recovery_incoming(make_state(311, [('m1', 19, 440)]), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'engage')
        # Healthy 311/408 (76.2% >= 65%) vs TWO ordinary mobs -> fight back; injured 220/408 (< 65%) vs two mobs -> retreat
        dec, det = worker.evaluate_recovery_incoming(make_state(311, [('m1', 16, 356), ('m2', 15, 330)]), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual((dec, det['reason']), ('engage', 'healthy_two_ordinary_attackers'))
        dec, _ = worker.evaluate_recovery_incoming(make_state(220, [('m1', 16, 356), ('m2', 15, 330)]), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'retreat')
        # Injured 265/408 vs wounded lv14 (187 HP) -> engage via HP advantage
        dec, det = worker.evaluate_recovery_incoming(make_state(265, [('m1', 14, 187)]), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'engage')
        self.assertEqual(det['reason'], 'self_hp_above_enemy')

    def test_stage_default_flags_applied_and_overridable(self):
        import leveling_rectangle as lr
        spec = {
            'stage_id': '18_19_barrens_ne',
            'field_seconds': 1440,
            'max_kills': 50,
            'short_step_approach': True,
            'reviewed_contact': True,
            'spawn_memory_file': 'data/stages/18_19_barrens_ne_spawns.json',
            'default_flags': {
                'engage_on_contact_trial': True,
                'bounded_add_trial': True,
                'skip_gray_mobs': True,
                'dynamic_patrol': True,
                'warrior_combat': True,
            },
        }
        empty_args = types.SimpleNamespace(
            stage_id=None, engage_on_contact_trial=False, contact_benchmark_10m=False,
            bounded_add_trial=False, field_seconds=None, max_kills=None,
            skip_gray_mobs=False, dynamic_patrol=False, patrol_min_spots=None,
            spot_radius=None, attack_radius=None, spawn_memory_file=None,
            warrior_combat=False, no_stage_defaults=False,
        )
        p = dict(spec)
        lr.apply_runtime_options(spec, p, empty_args)
        self.assertTrue(p['engage_on_contact_trial'])
        self.assertTrue(p['bounded_add_trial'])
        self.assertTrue(p['skip_gray_mobs'])
        self.assertTrue(p['dynamic_patrol'])
        self.assertTrue(p['warrior_combat'])
        self.assertEqual(p['field_seconds'], 1440)
        self.assertEqual(p['max_kills'], 50)
        self.assertEqual(p['spawn_memory_file'], 'data/stages/18_19_barrens_ne_spawns.json')

        # --no-stage-defaults ignores stage default_flags and spawn_memory_file
        raw_args = types.SimpleNamespace(**{**empty_args.__dict__, 'no_stage_defaults': True})
        p2 = dict(spec)
        lr.apply_runtime_options(spec, p2, raw_args)
        self.assertFalse(p2.get('warrior_combat', False))
        self.assertNotIn('spawn_memory_file', p2)

        # Legacy CLI-only --engage-on-contact-trial without default_flags preserves 120s/2-kill cap
        legacy_spec = {'field_seconds': 600, 'max_kills': 40, 'short_step_approach': True, 'reviewed_contact': True}
        cli_args = types.SimpleNamespace(**{**empty_args.__dict__, 'engage_on_contact_trial': True})
        p3 = dict(legacy_spec)
        lr.apply_runtime_options(legacy_spec, p3, cli_args)
        self.assertEqual(p3['field_seconds'], 120)
        self.assertEqual(p3['max_kills'], 2)

    def test_graceful_stop_signal_handler_first_sets_flag_second_raises(self):
        import signal
        state = {'reason': None, 'count': 0, 'epoch': None}
        prev = worker.install_graceful_stop_handlers(state)
        try:
            handler = signal.getsignal(signal.SIGINT)
            handler(signal.SIGINT, None)
            self.assertEqual(state['count'], 1)
            self.assertTrue(state['reason'].startswith('graceful_stop_signal:'))
            with self.assertRaises(KeyboardInterrupt):
                handler(signal.SIGINT, None)
        finally:
            worker.restore_signal_handlers(prev)

    def test_reviewed_nw_barrens_neighbor_policy_rules(self):
        from agent_wow_neighbor_policy import evaluate
        rows = {
            3682: {'entry': 3682, 'faction': 29, 'type': 7, 'rank': 0},
            4166: {'entry': 4166, 'faction': 188, 'type': 8, 'rank': 0},
            3426: {'entry': 3426, 'faction': 189, 'type': 1, 'rank': 0},
            3245: {'entry': 3245, 'faction': 14, 'type': 1, 'rank': 0},
            3256: {'entry': 3256, 'faction': 48, 'type': 1, 'rank': 0},
            3241: {'entry': 3241, 'faction': 16, 'type': 1, 'rank': 0},
        }
        here = [700.0, -1900.0, 92.0]
        target = {'guid': 't_raptor', 'entry': 3256, 'position': [703.0, -1900.0, 92.0]}
        objs = [
            {'guid': 'vendor', 'type_id': 3, 'entry': 3682, 'level': 48, 'rank': 0, 'health': 2000,
             'movement': {'position_xyzo': [702.0, -1900.0, 92.0, 0.0]}},
            {'guid': 'gazelle', 'type_id': 3, 'entry': 4166, 'level': 3, 'rank': 0, 'health': 40,
             'movement': {'position_xyzo': [701.0, -1901.0, 92.0, 0.0]}},
            {'guid': 'zhevra_far', 'type_id': 3, 'entry': 3426, 'level': 18, 'rank': 0, 'faction': 189, 'health': 417,
             'movement': {'position_xyzo': [715.0, -1900.0, 92.0, 0.0]}},
            {'guid': 'zhevra_close', 'type_id': 3, 'entry': 3426, 'level': 18, 'rank': 0, 'faction': 189, 'health': 417,
             'movement': {'position_xyzo': [705.0, -1900.0, 92.0, 0.0]}},
            {'guid': 'strider_far', 'type_id': 3, 'entry': 3245, 'level': 17, 'rank': 0, 'health': 386,
             'movement': {'position_xyzo': [726.0, -1900.0, 92.0, 0.0]}},
            {'guid': 'strider_close', 'type_id': 3, 'entry': 3245, 'level': 17, 'rank': 0, 'health': 386,
             'movement': {'position_xyzo': [717.0, -1900.0, 92.0, 0.0]}},
            {'guid': 'raptor_far', 'type_id': 3, 'entry': 3256, 'level': 18, 'rank': 0, 'health': 417,
             'movement': {'position_xyzo': [725.0, -1900.0, 92.0, 0.0]}},
            {'guid': 'raptor_assist', 'type_id': 3, 'entry': 3256, 'level': 16, 'rank': 0, 'health': 356,
             'movement': {'position_xyzo': [714.0, -1900.0, 92.0, 0.0]}},
            {'guid': 'lion_far', 'type_id': 3, 'entry': 3241, 'level': 16, 'rank': 0, 'health': 356,
             'movement': {'position_xyzo': [725.0, -1900.0, 92.0, 0.0]}},
            {'guid': 'lion_close', 'type_id': 3, 'entry': 3241, 'level': 16, 'rank': 0, 'health': 356,
             'movement': {'position_xyzo': [715.0, -1900.0, 92.0, 0.0]}},
        ]
        state = {'self': {'level': 19}, 'visible_objects': objs}
        recs = {r['neighbor']: r for r in evaluate(state, target, here, 0, rows, set(), True)}
        self.assertFalse(recs['vendor']['blocked'])
        self.assertFalse(recs['gazelle']['blocked'])
        self.assertFalse(recs['zhevra_far']['blocked'])
        self.assertTrue(recs['zhevra_close']['blocked'])
        self.assertFalse(recs['strider_far']['blocked'])
        self.assertTrue(recs['strider_close']['blocked'])
        self.assertFalse(recs['raptor_far']['blocked'])
        self.assertTrue(recs['raptor_assist']['blocked'])
        self.assertFalse(recs['lion_far']['blocked'])
        self.assertTrue(recs['lion_close']['blocked'])

    def test_reviewed_south_barrens_neighbor_policy_rules(self):
        from agent_wow_neighbor_policy import evaluate
        rows = {
            3466: {'entry': 3466, 'faction': 189, 'type': 1, 'rank': 0},
            3239: {'entry': 3239, 'faction': 16, 'type': 1, 'rank': 0},
            3240: {'entry': 3240, 'faction': 14, 'type': 1, 'rank': 0},
            3463: {'entry': 3463, 'faction': 189, 'type': 1, 'rank': 0},
            4129: {'entry': 4129, 'faction': 38, 'type': 1, 'rank': 0},
            3424: {'entry': 3424, 'faction': 14, 'type': 1, 'rank': 0},
        }
        here = [-2500.0, -1850.0, 93.0]
        target = {'guid': 't_liz', 'entry': 3239, 'position': [-2503.0, -1850.0, 93.0]}
        objs = [
            {'guid': 'courser_far', 'type_id': 3, 'entry': 3466, 'level': 21, 'rank': 0, 'faction': 189, 'health': 520,
             'movement': {'position_xyzo': [-2515.0, -1850.0, 93.0, 0.0]}},
            {'guid': 'courser_close', 'type_id': 3, 'entry': 3466, 'level': 21, 'rank': 0, 'faction': 189, 'health': 520,
             'movement': {'position_xyzo': [-2505.0, -1850.0, 93.0, 0.0]}},
            {'guid': 'liz_far', 'type_id': 3, 'entry': 3239, 'level': 21, 'rank': 0, 'health': 520,
             'movement': {'position_xyzo': [-2523.0, -1850.0, 93.0, 0.0]}},
            {'guid': 'liz_close', 'type_id': 3, 'entry': 3239, 'level': 21, 'rank': 0, 'health': 520,
             'movement': {'position_xyzo': [-2514.0, -1850.0, 93.0, 0.0]}},
            {'guid': 'hawk_unreviewed', 'type_id': 3, 'entry': 3424, 'level': 22, 'rank': 0, 'health': 540,
             'movement': {'position_xyzo': [-2525.0, -1850.0, 93.0, 0.0]}},
            {'guid': 'hawk_unreviewed_close', 'type_id': 3, 'entry': 3424, 'level': 22, 'rank': 0, 'health': 540,
             'movement': {'position_xyzo': [-2520.0, -1850.0, 93.0, 0.0]}},
            {'guid': 'hawk_overlevel', 'type_id': 3, 'entry': 3424, 'level': 23, 'rank': 0, 'health': 600,
             'movement': {'position_xyzo': [-2525.0, -1850.0, 93.0, 0.0]}},
            {'guid': 'hawk_plus3', 'type_id': 3, 'entry': 3424, 'level': 24, 'rank': 0, 'health': 660,
             'movement': {'position_xyzo': [-2525.0, -1850.0, 93.0, 0.0]}},
        ]
        state = {'self': {'level': 21}, 'visible_objects': objs}
        recs = {r['neighbor']: r for r in evaluate(state, target, here, 0, rows, set(), True)}
        self.assertFalse(recs['courser_far']['blocked'])
        self.assertTrue(recs['courser_close']['blocked'])
        self.assertFalse(recs['liz_far']['blocked'])
        self.assertTrue(recs['liz_close']['blocked'])
        # Default max_defend_level_delta=2: +1/+2 unreviewed ordinary mobs use real aggro envelope (not blocked at 25yd),
        # while +3 still hits conservative 30yd fallback; max_defend_level_delta=1 preserves +2 30yd fallback.
        self.assertFalse(recs['hawk_unreviewed']['blocked'])
        self.assertTrue(recs['hawk_unreviewed_close']['blocked'])
        self.assertFalse(recs['hawk_overlevel']['blocked'])
        self.assertTrue(recs['hawk_plus3']['blocked'])
        recs_d1 = {r['neighbor']: r for r in evaluate(state, target, here, 0, rows, set(), True, max_defend_level_delta=1)}
        self.assertTrue(recs_d1['hawk_overlevel']['blocked'])

    def test_dispatch_guard_allows_bounded_add_self_defense_but_blocks_voluntary_blocked_exit(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_dispatch', ROOT / 'data/stages/19_20_barrens_nw.json', char_guid='9')
        worker.P['reviewed_contact'] = True
        worker.P['engage_on_contact_trial'] = True
        origin = [658.5, -1907.4, 91.9]
        anchor = [787.0, -1819.0, 91.9]
        # Breadcrumb escape passing near a non-attacking lv15 lion at (665.6, -1884.2)
        escape = {'origin': origin, 'points': [
            {'x': 658.5, 'y': -1907.4, 'z': 91.9},
            {'x': 672.0, 'y': -1890.0, 'z': 91.9},
            {'x': 787.0, 'y': -1819.0, 'z': 91.9},
        ], 'safe_anchor': anchor}
        target_obj = {
            'guid': 'raptor1', 'type_id': 3, 'entry': 3256, 'level': 16, 'rank': 0, 'health': 356,
            'in_combat': True, 'target_guid': '9',
            'movement': {'position_xyzo': [657.7, -1908.0, 91.7, 0.0]},
        }
        lion_obj = {
            'guid': 'lion1', 'type_id': 3, 'entry': 3241, 'level': 15, 'rank': 0, 'health': 328,
            'in_combat': False, 'target_guid': None,
            'movement': {'position_xyzo': [665.6, -1884.2, 91.7, 0.0]},
        }
        state = {
            'self': {'level': 19, 'health': 433, 'max_health': 433, 'in_combat': True, 'ghost': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [target_obj, lion_obj],
            'event_log': [{'kind': 'attack_start', 'attack': {'attacker_guid': 'raptor1', 'target_guid': '9'}}],
        }
        contact = {'target_guid': 'raptor1', 'monotonic_ms': 1000.0, 'distance': 1.1, 'target_position': [657.7, -1908.0, 91.7]}
        hostile = {3241, 3256}
        # Voluntary pull (handoff=None) MUST still be blocked by exit_live_risk_at_dispatch
        stopped_vol, _ = worker.evaluate_dispatch_guard(
            state, 'raptor1', 'raptor1', origin, lambda: 1050.0,
            200.0, 100.0, contact, escape, anchor, hostile, True, None,
            lambda s, g: True, lambda s, g: True, lambda *a: [], 10,
        )
        self.assertIsNotNone(stopped_vol)
        self.assertEqual(stopped_vol[0], 'exit_live_risk_at_dispatch')
        # Active eligible self-defense (handoff='bounded_add_trial') MUST be allowed to fight back
        stopped_def, tel = worker.evaluate_dispatch_guard(
            state, 'raptor1', 'raptor1', origin, lambda: 1050.0,
            200.0, 100.0, contact, escape, anchor, hostile, True, 'bounded_add_trial',
            lambda s, g: True, lambda s, g: True, lambda *a: [], 10,
        )
        self.assertIsNone(stopped_def)
        self.assertIsNotNone(tel)

    def test_transient_range_cooldown_and_blocker_blacklist_unlock(self):
        streaks = {}
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'target_outside_bounds_range_or_eligibility', 'mobA', streaks, 100.0, adaptive=True
            ),
            2.0,
        )
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'target_outside_bounds_range_or_eligibility', 'mobA', streaks, 105.0, adaptive=True
            ),
            5.0,
        )
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'target_outside_bounds_range_or_eligibility', 'mobA', streaks, 112.0, adaptive=True
            ),
            20.0,
        )
        retry_at = {'mob_close': 150.0, 'mob_far': 150.0, 'mob_neighbor': 150.0}
        retry_reasons = {
            'mob_close': 'target_outside_bounds_range_or_eligibility',
            'mob_far': 'target_outside_bounds_range_or_eligibility',
            'mob_neighbor': 'neighbor_risk_rejected',
        }
        blockers = [
            {'guid': 'mob_close', 'current_player_distance': 19.5},
            {'guid': 'mob_far', 'current_player_distance': 29.2},
            {'guid': 'mob_neighbor', 'current_player_distance': 16.0},
        ]
        cleared = worker.clear_transient_blocker_blacklists(blockers, retry_at, retry_reasons, max_distance=28.0)
        self.assertEqual(cleared, ['mob_close'])
        self.assertNotIn('mob_close', retry_at)
        self.assertIn('mob_far', retry_at)
        self.assertIn('mob_neighbor', retry_at)

    def test_chain2_single_attacker_hp_tiers_and_precharge_distance(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_nw', ROOT / 'data/stages/19_20_barrens_nw.json', char_guid='9')
        here = [654.25, -1883.66, 93.0]
        escape = {'origin': list(here), 'points': [list(here)]}

        def make_state(self_hp, entry, lv, hp, pos=(656.0, -1883.0, 93.0), rank=0):
            return {
                'self': {'guid': '9', 'level': 19, 'health': self_hp, 'max_health': 433, 'ghost': False, 'in_combat': True},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [{
                    'guid': 'mob1', 'type_id': 3, 'entry': entry, 'rank': rank, 'level': lv,
                    'health': hp, 'max_health': hp,
                    'movement': {'position_xyzo': [pos[0], pos[1], pos[2], 0.0]},
                }],
                'event_log': [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'mob1', 'target_guid': '9'}}],
            }

        # s10 (94.5% HP vs lv18) and s5 (87.1% HP vs lv18) must engage
        dec, det = worker.evaluate_recovery_incoming(make_state(409, 3256, 18, 417), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual((dec, det['reason']), ('engage', 'healthy_single_near_level_attacker'))
        dec, _ = worker.evaluate_recovery_incoming(make_state(377, 3256, 18, 417), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'engage')
        # s2 (67.4% vs lv17) and s9 (69.5% vs lv16) must engage
        dec, det = worker.evaluate_recovery_incoming(make_state(292, 3256, 17, 386), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual((dec, det['reason']), ('engage', 'healthy_single_lower_level_attacker'))
        dec, _ = worker.evaluate_recovery_incoming(make_state(301, 3245, 16, 356), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'engage')
        # s8 (56.6% >= 45% vs lv16 -3) now fights back; s4 (37.6% < 45% vs lv16) still retreats safely
        dec, _ = worker.evaluate_recovery_incoming(make_state(245, 3245, 16, 356), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'engage')
        dec, _ = worker.evaluate_recovery_incoming(make_state(163, 3256, 16, 356), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual(dec, 'retreat')
        # s3 seq 2780: valid lv17 prowler whose stale pre-charge position is 47.1 yd away must engage, not attacker_ineligible
        dec, _ = worker.evaluate_recovery_incoming(
            make_state(345, 3245, 17, 386, pos=(700.45, -1892.89, 91.74)), here, escape, 100, lambda s, g: True, 0
        )
        self.assertEqual(dec, 'engage')
        # Elite or wrong entry or player outside bounds must STILL retreat
        dec, det = worker.evaluate_recovery_incoming(make_state(433, 3245, 17, 386, rank=1), here, escape, 100, lambda s, g: True, 0)
        self.assertEqual((dec, det['reason']), ('retreat', 'attacker_ineligible'))
        out_here = [470.0, -1830.0, 92.0]
        dec, det = worker.evaluate_recovery_incoming(make_state(433, 3245, 17, 386), out_here, {'origin': out_here, 'points': [out_here]}, 100, lambda s, g: True, 0)
        self.assertEqual((dec, det['reason']), ('retreat', 'unsafe_recovery_state'))
        # Melee self-defense across rectangle edge (player inside at X=482, mob at X=479.1) allowed when defending=True, blocked for voluntary pull
        edge_here = [482.0, -1830.0, 92.0]
        edge_mob = {'guid': 'edge1', 'entry': 3256, 'rank': 0, 'level': 18, 'health': 417}
        self.assertFalse(worker.allowed(edge_mob, [479.1, -1830.0, 92.0], edge_here, defending=False, player_level=19))
        self.assertTrue(worker.allowed(edge_mob, [479.1, -1830.0, 92.0], edge_here, defending=True, player_level=19))

    def test_in_session_resume_gate_and_execution_paths(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_resume', ROOT / 'data/stages/19_20_barrens_nw.json', char_guid='9')

        base_kw = dict(
            enabled=True,
            field_stop='combat_recovery_retreat',
            stop_requested_reason=None,
            kills=5,
            max_kills=200,
            last_resume_kills=0,
            resumes_done=0,
            max_resumes=3,
            remaining_seconds=600.0,
            min_remaining_seconds=180.0,
            self_state={'level': 19, 'health': 280, 'ghost': False},
            has_valid_escape=True,
            has_corridor=True,
        )
        self.assertEqual(worker.can_resume_in_session(**base_kw), (True, 'eligible'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'kills': 0}), (False, 'no_kill_since_last_resume'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'last_resume_kills': 5}), (False, 'no_kill_since_last_resume'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'resumes_done': 3}), (False, 'max_resumes_reached'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'remaining_seconds': 150.0}), (False, 'insufficient_remaining_time'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'field_stop': 'stop_level_reached'}), (False, 'stop_not_resumable'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'field_stop': 'bounded patrol without a confirmed kill'}), (False, 'stop_not_resumable'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'stop_requested_reason': 'graceful_stop_signal:2'}), (False, 'stop_requested'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'self_state': {'level': 20, 'health': 459, 'ghost': False}}), (False, 'level_out_of_stage'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'self_state': {'level': 19, 'health': 0, 'ghost': True}}), (False, 'dead_or_ghost'))

        # Happy path: retreat -> readiness -> 1 blocked corridor retry then clear -> reset -> move -> rebind
        anchor = [787.0, -1819.0, 91.90552]
        goal = [710.0, -1820.0, 91.89944]
        now = [100.0]
        pos = [[650.0, -1880.0, 92.0]]
        events = []
        corridor_checks = [0]

        def clock():
            return now[0]

        def sleep(dt):
            now[0] += dt

        def full_state():
            return {
                'self': {'level': 19, 'health': 433, 'max_health': 433, 'ghost': False, 'in_combat': False},
                'transport_poll': {'caught_up': True},
                'errors': [],
            }

        def retreat_fn():
            events.append('retreat')
            now[0] += 35.0
            pos[0] = list(anchor)

        def readiness_fn(_limit):
            events.append('readiness')
            now[0] += 18.0
            return True

        def assess_fn(_s, _origin, _pts):
            corridor_checks[0] += 1
            return corridor_checks[0] >= 3  # blocked once, then out+back both clear

        def move_out_fn(_pts):
            events.append('move_out')
            now[0] += 14.0
            pos[0] = list(goal)
            return True

        ok, rec = worker.execute_anchor_retreat_and_resume(
            reason='combat_recovery_retreat',
            kills_so_far=10,
            anchor=anchor,
            goal=goal,
            out_points=[anchor, goal],
            back_points=[goal, anchor],
            deadline=900.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos[0],
            drain_fn=full_state,
            retreat_fn=retreat_fn,
            readiness_fn=readiness_fn,
            assess_path_fn=assess_fn,
            reset_escape_to_anchor_fn=lambda: events.append('reset_escape'),
            move_out_fn=move_out_fn,
            rebind_escape_to_back_fn=lambda h: events.append(('rebind_back', h)),
            inside_fn=lambda p: True,
            active_attackers_fn=lambda s: [],
            clock=clock,
            wall_clock=lambda: 1000.0,
            sleep=sleep,
        )
        self.assertTrue(ok)
        self.assertEqual(rec['status'], 'resumed')
        self.assertEqual(events, ['retreat', 'readiness', 'reset_escape', 'move_out', ('rebind_back', goal)])
        self.assertGreaterEqual(rec['total_seconds'], 67.0)

        # Abort path: re-entry move blocked mid-way must NOT rebind back escape
        events.clear()
        pos[0] = [650.0, -1880.0, 92.0]
        ok2, rec2 = worker.execute_anchor_retreat_and_resume(
            reason='unsafe hold',
            kills_so_far=10,
            anchor=anchor,
            goal=goal,
            out_points=[anchor, goal],
            back_points=[goal, anchor],
            deadline=900.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos[0],
            drain_fn=full_state,
            retreat_fn=retreat_fn,
            readiness_fn=readiness_fn,
            assess_path_fn=lambda s, o, p: True,
            reset_escape_to_anchor_fn=lambda: events.append('reset_escape'),
            move_out_fn=lambda _pts: False,
            rebind_escape_to_back_fn=lambda h: events.append('rebind_back'),
            inside_fn=lambda p: True,
            active_attackers_fn=lambda s: [],
            clock=clock,
            wall_clock=lambda: 1000.0,
            sleep=sleep,
        )
        self.assertFalse(ok2)
        self.assertEqual(rec2['status'], 'aborted_reentry_move')
        self.assertNotIn('rebind_back', events)

        # Abort path: stop_requested during readiness aborts cleanly at anchor without moving out
        events.clear()
        pos[0] = [650.0, -1880.0, 92.0]
        stop_box = {'reason': None}
        def readiness_then_stop(_limit):
            stop_box['reason'] = 'graceful_stop_signal:2'
            return True
        ok3, rec3 = worker.execute_anchor_retreat_and_resume(
            reason='recovery_incoming_hp_disadvantage',
            kills_so_far=10,
            anchor=anchor,
            goal=goal,
            out_points=[anchor, goal],
            back_points=[goal, anchor],
            deadline=900.0,
            stop_requested=stop_box,
            get_pos=lambda: pos[0],
            drain_fn=full_state,
            retreat_fn=retreat_fn,
            readiness_fn=readiness_then_stop,
            assess_path_fn=lambda s, o, p: True,
            reset_escape_to_anchor_fn=lambda: events.append('reset_escape'),
            move_out_fn=move_out_fn,
            rebind_escape_to_back_fn=lambda h: events.append('rebind_back'),
            inside_fn=lambda p: True,
            active_attackers_fn=lambda s: [],
            clock=clock,
            wall_clock=lambda: 1000.0,
            sleep=sleep,
        )
        self.assertFalse(ok3)
        self.assertEqual(rec3['status'], 'aborted_stop_requested')
        self.assertEqual(events, ['retreat'])

    def test_move_chunk_caps_and_guard_retreat_tail_and_taurajo_stage(self):
        # 1) Phase-aware chunk caps
        self.assertEqual(worker.move_chunk_caps('migration', {'engage_on_contact_trial': True}), (12, 24))
        self.assertEqual(worker.move_chunk_caps('search', {'engage_on_contact_trial': True}), (12, 18))
        self.assertEqual(worker.move_chunk_caps('approach', {'engage_on_contact_trial': True}), (10, 10))
        self.assertEqual(worker.move_chunk_caps('approach', {'engage_on_contact_trial': False}), (7, 7))
        self.assertEqual(worker.move_chunk_caps('migration', {'return_only': True}), (7, 7))
        self.assertEqual(worker.move_chunk_caps('search', {'move_chunk_yards': {'search': 15}}), (12.0, 15.0))

        # 2) Guard retreat tail sprints into guard cover while in combat, then returns cleanly to anchor
        anchor = [-2445.0, -2060.0, 97.7301]
        mid1 = [-2420.0, -2030.0, 98.0]
        end = [-2372.26, -1950.79, 96.2]
        to_ref = [anchor, mid1, end]
        from_ref = [end, mid1, anchor]
        pos = [list(anchor)]
        t = [100.0]
        step_n = [0]
        moves = []

        def drain():
            # Combat drops after 2 outbound chunks inside guard cover!
            in_c = step_n[0] < 2
            return {
                'self': {'guid': '9', 'health': 240 if in_c else 260, 'max_health': 486, 'ghost': False, 'in_combat': in_c},
                'visible_objects': [],
                'event_log': [],
            }

        def follow(chunk):
            step_n[0] += 1
            dest = [chunk[-1]['x'], chunk[-1]['y'], chunk[-1]['z']]
            t[0] += 4.0
            return {'result': {'submittedPosition': dest + [0.0]}}

        rec = worker.retreat_through_guard_tail(
            to_refuge=to_ref,
            from_refuge=from_ref,
            safe_anchor=anchor,
            self_guid='9',
            get_pos=lambda: pos[0],
            set_pos=lambda land: pos.__setitem__(0, list(land[:3])),
            drain_fn=drain,
            follow_path_fn=follow,
            record_move_fn=lambda ph, o, ch, act: moves.append((ph, act)),
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        self.assertEqual(rec['status'], 'cleared_and_returned')
        self.assertTrue(rec['cleared_combat'])
        self.assertTrue(rec['returned_to_anchor'])
        self.assertGreaterEqual(rec['chunks_out'], 2)
        self.assertGreaterEqual(rec['chunks_back'], 1)
        self.assertEqual(pos[0], anchor)
        self.assertTrue(any(ph == 'recovery_guard_tail' for ph, _ in moves))
        self.assertTrue(any(ph == 'recovery_guard_return' for ph, _ in moves))

        # 3) Verify 21_22_barrens_south.json has valid guard_retreat_tail, town_service, 45m window, zero .cache
        p21 = ROOT / 'data/stages/21_22_barrens_south.json'
        raw = p21.read_text(encoding='utf-8')
        self.assertNotIn('.cache/', raw)
        spec = json.loads(raw)
        self.assertEqual(spec['field_seconds'], 2700)
        self.assertTrue(spec['default_flags']['auto_loot'])
        self.assertTrue(spec['default_flags']['auto_town_service'])
        to_r, from_r = worker.resolve_guard_retreat_tail(spec)
        self.assertIsNotNone(to_r)
        self.assertIsNotNone(from_r)
        self.assertEqual(spec['town_service']['vendor_entry'], 10380)

    def test_observed_nav_query_escape_combat_safe_and_dead_reject(self):
        state = {
            'self': {'health': 180, 'max_health': 486, 'ghost': False, 'in_combat': True},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [{'guid': 'mob1', 'type_id': 3, 'health': 300}],
            'event_log': [{'kind': 'attack_start', 'attack': {'attacker_guid': 'mob1', 'target_guid': '9'}}],
        }
        backend = types.SimpleNamespace(drain=lambda: state, cursor=722, self_guid='9')
        records = []
        # 1) Non-persistent ObservedNav refuses emergency escape queries (never spawns slow subprocesses in combat)
        nav_non = obs_nav.ObservedNav(backend, '/bin/true', '/tmp', records.append, persistent=False)
        with self.assertRaises(obs_nav.NavCandidateUnavailable):
            nav_non.query_escape([0, 0, 0], [10, 0, 0])

        # 2) Persistent ObservedNav allows query_escape while in combat & injured (while __call__ still yields!)
        nav = obs_nav.ObservedNav(backend, '/bin/true', '/tmp', records.append, persistent=True)
        nav._query_persistent = lambda cmd, timeout: {'status': 'PASS', 'surface_samples': [[0, 0, 0], [10, 0, 0]]}
        with self.assertRaises(obs_nav.PlanningYield):
            nav([0, 0, 0], [10, 0, 0])
        res = nav.query_escape([0, 0, 0], [10, 0, 0], timeout=0.2)
        self.assertEqual(res['status'], 'PASS')
        self.assertEqual(records[-1]['phase'], 'emergency_escape_nav')

        # 3) Dead/ghost aborts even query_escape cleanly
        state['self']['health'] = 0
        with self.assertRaises(obs_nav.PlanningYield):
            nav.query_escape([0, 0, 0], [10, 0, 0], timeout=0.2)

    def test_escape_geometry_metrics_and_corridor_across_stages(self):
        # All 3 versioned stage base.back paths must be clean (not crooked, not bloated, inside corridor)
        for rel in (
            'data/stages/18_19_barrens_ne.json',
            'data/stages/19_20_barrens_nw.json',
            'data/stages/21_22_barrens_south.json',
        ):
            spec = json.loads((ROOT / rel).read_text(encoding='utf-8'))
            back = spec['base']['back']
            anc = spec['base']['login_anchor']
            m = worker.escape_geometry_metrics(back, back[0], anc)
            self.assertFalse(m['crooked'], f'{rel} base.back unexpectedly crooked: {m}')
            self.assertFalse(m['bloated'], f'{rel} base.back unexpectedly bloated: {m}')
            self.assertTrue(worker.in_escape_corridor(back, spec['bounds'], back))

        # Out-of-corridor stray point is rejected
        spec21 = json.loads((ROOT / 'data/stages/21_22_barrens_south.json').read_text(encoding='utf-8'))
        bad_path = [spec21['base']['goal'], [-1500.0, -1500.0, 92.0], spec21['base']['login_anchor']]
        self.assertFalse(worker.in_escape_corridor(bad_path, spec21['bounds'], spec21['base']['back']))

        # Synthetic Z-shaped hairpin path is flagged as crooked
        anc = [0.0, 0.0, 0.0]
        zigzag = [
            [0.0, 120.0, 0.0],
            [0.0, 80.0, 0.0],
            [20.0, 130.0, 0.0],  # 180-ish reversal away from anchor!
            [20.0, 40.0, 0.0],
            anc,
        ]
        m_zig = worker.escape_geometry_metrics(zigzag, zigzag[0], anc)
        self.assertTrue(m_zig['crooked'])
        self.assertGreaterEqual(m_zig['sharp_turns'], 2)
        self.assertGreater(m_zig['max_away_yards'], 40.0)
        self.assertTrue(m_zig['needs_straightening'])

    def test_straighten_escape_scoring_avoids_adds_and_falls_back_cleanly(self):
        import math
        anchor = [0.0, 0.0, 0.0]
        start = [0.0, 100.0, 0.0]
        goal = [40.0, 60.0, 0.0]
        bounds = [-20.0, 80.0, -10.0, 140.0]

        def line_pts(a, b, step=2.0):
            d = math.dist(a, b)
            n = max(1, int(math.ceil(d / step)))
            return [[a[j] + (b[j] - a[j]) * i / n for j in range(3)] for i in range(n + 1)]

        route_back = line_pts(goal, anchor)
        # Crooked current escape: goes to (0, 60), reverses BACKWARD to (0, 130), then to goal -> anchor
        crooked_raw = line_pts(start, [0.0, 60.0, 0.0]) + line_pts([0.0, 60.0, 0.0], [0.0, 130.0, 0.0])[1:] + line_pts([0.0, 130.0, 0.0], goal)[1:] + route_back[1:]
        crooked_escape = {
            'origin': list(start),
            'points': [dict(zip(('x', 'y', 'z'), p)) for p in crooked_raw],
            'safe_anchor': list(anchor),
            'source': 'breadcrumb_test',
        }
        hostile = {3239}

        def make_state(extra_mobs):
            return {
                'self': {'guid': '9', 'level': 21, 'health': 400, 'max_health': 486, 'ghost': False, 'in_combat': True},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [
                    {'guid': 'att1', 'type_id': 3, 'entry': 3239, 'level': 21, 'health': 400,
                     'movement': {'position_xyzo': [0.0, 112.0, 0.0, 0.0]}},
                    *extra_mobs,
                ],
                'event_log': [{'kind': 'attack_start', 'attack': {'attacker_guid': 'att1', 'target_guid': '9'}}],
            }

        class FakeStraightNav:
            persistent = True
            def __init__(self, fail=False):
                self.fail = fail
            def reset(self):
                pass
            def query_escape(self, a, b, *, timeout=0.25):
                if self.fail:
                    raise obs_nav.NavCandidateUnavailable('timeout')
                return {'status': 'PASS', 'surface_samples': line_pts(a, b)}
            def __call__(self, a, b):
                return self.query_escape(a, b)

        # 1) Direct path has 1 extra same-level mob at (0, 50), while via-goal has 0 adds -> picks via-goal!
        st_add = make_state([
            {'guid': 'mob_mid', 'type_id': 3, 'entry': 3239, 'level': 21, 'health': 400,
             'movement': {'position_xyzo': [0.0, 50.0, 0.0, 0.0]}},
        ])
        bk = types.SimpleNamespace(_nav=FakeStraightNav(), _densify=session.PureNetworkBackend._densify)
        rebound, info = worker.straighten_escape(
            escape=crooked_escape, actual=start, anchor=anchor, bounds=bounds,
            route_back=route_back, reviewed_returns=[{'node': goal, 'path': route_back, 'source': 'reviewed_goal_return'}],
            state=st_add, hostile=hostile, self_guid='9', now=1000, backend=bk, emergency=True,
        )
        self.assertIsNotNone(info)
        self.assertEqual(info['new_hostile_adds'], 0)
        self.assertEqual(info['after_sharp_turns'], 0)
        self.assertNotIn('direct_anchor', info['source'])

        # 2) Direct path clear of extra mobs -> picks direct_anchor (~100yd)!
        st_clear = make_state([])
        rebound2, info2 = worker.straighten_escape(
            escape=crooked_escape, actual=start, anchor=anchor, bounds=bounds,
            route_back=route_back, reviewed_returns=[{'node': goal, 'path': route_back, 'source': 'reviewed_goal_return'}],
            state=st_clear, hostile=hostile, self_guid='9', now=1000, backend=bk, emergency=True,
        )
        self.assertIsNotNone(info2)
        self.assertEqual(info2['source'], 'emergency_direct_anchor')
        self.assertLessEqual(info2['after_yards'], 101.0)
        self.assertEqual(info2['after_sharp_turns'], 0)

        # 3) Nav timeout falls back cleanly without raising
        bk_fail = types.SimpleNamespace(_nav=FakeStraightNav(fail=True), _densify=session.PureNetworkBackend._densify)
        rebound3, info3 = worker.straighten_escape(
            escape=crooked_escape, actual=start, anchor=anchor, bounds=bounds,
            route_back=route_back, reviewed_returns=[],
            state=st_clear, hostile=hostile, self_guid='9', now=1000, backend=bk_fail, emergency=True,
        )
        self.assertIsNone(info3)
        self.assertIs(rebound3, crooked_escape)

    def test_push_s1_real_replay_straightens_fatal_zigzag_retreat_with_resident_nav(self):
        nav_bin = ROOT / '.cache/region_nav_resident'
        mmaps = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')
        rpt_path = ROOT / 'results/pure_network/trial_level22_taurajo_push_20261128_s1.json'
        pkt_path = ROOT / 'results/pure_network/agent_wow_bridge_level22_taurajo_push_20261128_s1.packets.json'
        if not (nav_bin.is_file() and mmaps.is_dir() and rpt_path.is_file() and pkt_path.is_file()):
            self.skipTest('resident nav or push_s1 real trace not available in this environment')

        from agent_wow_surface_plan import hostile_entries_from_rows, load_world_rows
        from agent_wow_worldstate import IncrementalWorld

        spec = json.loads((ROOT / 'data/stages/21_22_barrens_south.json').read_text(encoding='utf-8'))
        rpt = json.loads(rpt_path.read_text(encoding='utf-8'))
        cap = json.loads(pkt_path.read_text(encoding='utf-8'))
        iw = IncrementalWorld(cap['session_id'], '9')
        st722 = iw.apply([p for p in cap['packets'] if p['sequence'] <= 722])
        st722['transport_poll'] = {'caught_up': True}
        st722['errors'] = []
        now_ms = next(p['monotonic_ms'] for p in cap['packets'] if p['sequence'] == 722)
        origin = list(rpt['moves'][43]['actual'][:3])
        anchor = list(spec['base']['login_anchor'][:3])
        route_back = spec['base']['back']
        hostile = hostile_entries_from_rows(load_world_rows(spec.get('world_rows_file')))

        # Reconstruct the exact crooked retreat trail taken in m[44..52] + rest to anchor
        rec_pts = []
        for m in rpt['moves'][44:]:
            rec_pts.extend(m['points'])
        # Connect m[52] end cleanly back via route_back so the crooked trail reaches anchor
        crooked_tail = [dict(zip(('x', 'y', 'z'), p)) for p in route_back]
        crooked_escape = {
            'origin': origin,
            'points': [dict(zip(('x', 'y', 'z'), origin))] + rec_pts + crooked_tail,
            'safe_anchor': anchor,
            'source': 'push_s1_actual_breadcrumb',
        }
        before_m = worker.escape_geometry_metrics(crooked_escape['points'], origin, anchor)
        self.assertTrue(before_m['crooked'])
        self.assertGreaterEqual(before_m['sharp_turns'], 2)
        self.assertGreater(before_m['max_away_yards'], 50.0)

        nav_logs = []
        backend = types.SimpleNamespace(
            drain=lambda: st722, cursor=722, self_guid='9',
            _densify=session.PureNetworkBackend._densify,
        )
        nav = obs_nav.ObservedNav(backend, nav_bin, mmaps, nav_logs.append, persistent=True)
        backend._nav = nav
        try:
            self.assertTrue(nav.warm(origin))  # warm mmap tile as main() does at startup
            rebound, info = worker.straighten_escape(
                escape=crooked_escape,
                actual=origin,
                anchor=anchor,
                bounds=spec['bounds'],
                route_back=route_back,
                reviewed_returns=worker.build_reviewed_node_returns(spec),
                state=st722,
                hostile=hostile,
                self_guid='9',
                now=now_ms,
                backend=backend,
                emergency=True,
                max_targets=5,
                wall_budget=0.40,
                query_timeout=0.25,
            )
            self.assertIsNotNone(info)
            self.assertEqual(info['source'], 'emergency_direct_anchor')
            self.assertEqual(info['after_sharp_turns'], 0)
            self.assertLessEqual(info['after_max_away'], 2.0)
            self.assertLess(info['after_yards'], 320.0)
            self.assertEqual(info['new_hostile_adds'], 0)
            self.assertEqual(info['high_level_adds'], 0)
            self.assertLess(info['elapsed_ms'], 250.0)
            self.assertTrue(worker.validate_escape_points(rebound['points'], origin, anchor))
            self.assertTrue(worker.in_escape_corridor(rebound['points'], spec['bounds'], route_back))
        finally:
            nav.close()

    def test_neutral_transient_range_cooldown_and_safety_blacklist_preserved(self):
        # Transient range/timing drift (common on wandering neutral mobs like 3466)
        # uses the short adaptive ladder (2 -> 5 -> 20s) instead of 45s blacklist.
        # Same transient reason escalates along the short adaptive ladder (2 -> 5 -> 20s)
        streaks = {}
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'dispatch_distance_exceeds_5', 'zebra1', streaks, 100.0, adaptive=True
            ),
            2.0,
        )
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'dispatch_distance_exceeds_5', 'zebra1', streaks, 106.0, adaptive=True
            ),
            5.0,
        )
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'dispatch_distance_exceeds_5', 'zebra1', streaks, 115.0, adaptive=True
            ),
            20.0,
        )
        # Different transient reasons stay at 2.0s until same reason repeats or total safety cap (4) hits
        mixed = {}
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'dispatch_distance_exceeds_5', 'zebra_mix', mixed, 100.0, adaptive=True
            ),
            2.0,
        )
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'preconditions_not_met', 'zebra_mix', mixed, 106.0, adaptive=True,
                detail={'reason': 'prestart_range_exceeds_start_range'},
            ),
            2.0,
        )
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'preconditions_not_met', 'zebra_mix', mixed, 112.0, adaptive=True,
                detail={'reason': 'contact_age_exceeds_500ms'},
            ),
            2.0,
        )
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'preconditions_not_met', 'zebra_mix', mixed, 116.0, adaptive=True,
                detail={'reason': 'contact_motion_sequence_changed'},
            ),
            20.0,
        )
        # Rollback toggle restores exact legacy 45s cooldown
        self.assertEqual(
            worker.failure_cooldown_seconds(
                'dispatch_distance_exceeds_5', 'zebra2', {}, 100.0,
                adaptive=True, transient_range_short_cooldown=False,
            ),
            45,
        )
        # Safety-critical rejections MUST keep the full 45s blacklist untouched
        for safe_reason, detail in [
            ('neighbor_risk_rejected', None),
            ('exit_live_risk_at_dispatch', None),
            ('short_step_live_risk', None),
            ('preconditions_not_met', {'reason': 'prestart_low_health_out_of_combat'}),
            ('preconditions_not_met', {'reason': 'contact_attacker_mismatch'}),
            ('preconditions_not_met', None),
        ]:
            self.assertEqual(
                worker.failure_cooldown_seconds(
                    safe_reason, 'mob_safe', {}, 200.0, adaptive=True, detail=detail
                ),
                45,
                f'{safe_reason}/{detail} must retain 45s safety blacklist',
            )

    def test_visible_patrol_hint_planning_and_anti_add_guards(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        spec_path = ROOT / 'data/stages/21_22_barrens_south.json'
        worker.configure('fixture_hint', spec_path, char_guid='9')
        worker.P.update(json.loads(spec_path.read_text(encoding='utf-8')).get('default_flags') or {})
        worker.P['start_level'] = 22
        worker.P['stop_level'] = 23

        here = [-2530.0, -1900.0, 92.0]
        hostile = {3239}

        def straight_surface(a, b):
            dist = math.hypot(b[0] - a[0], b[1] - a[1])
            steps = max(2, int(math.ceil(dist / 2.0)))
            return [
                {'x': a[0] + (b[0] - a[0]) * i / steps,
                 'y': a[1] + (b[1] - a[1]) * i / steps,
                 'z': a[2] + (b[2] - a[2]) * i / steps}
                for i in range(steps + 1)
            ]

        def assess_fn(st, origin, ps, target=None):
            opts = {'selected_min': 1} if target else {}
            return not any(
                x['blocked']
                for x in worker.assess(st, origin, ps, target, hostile, 1000.0, set(), **opts)
            )

        def make_mob(guid, entry, lv, x, y, z=92.0):
            return {
                'guid': guid, 'type_id': 3, 'entry': entry, 'rank': 0,
                'level': lv, 'health': 500, 'max_health': 500,
                'movement': {'position_xyzo': [x, y, z, 0.0]},
            }

        def make_state(mobs):
            return {
                'self': {'guid': '9', 'level': 22, 'health': 1194, 'max_health': 1194, 'in_combat': False, 'ghost': False},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': mobs,
                'event_log': [],
            }

        # 1) Hostile 3239 in 30-38yd deadzone (33yd north): trimmed leg stops in [20.5, 23.5]yd safely!
        st1 = make_state([make_mob('mob_deadzone', 3239, 21, -2530.0, -1867.0)])
        leg1, atts1 = worker.plan_visible_patrol_leg(
            st1, here, 1000.0, set(), {}, {}, 10.0,
            hostile=hostile, heading=(0.0, 10.0),
            surface_fn=straight_surface, assess_path_fn=assess_fn,
        )
        self.assertIsNotNone(leg1)
        self.assertEqual(leg1['unit']['guid'], 'mob_deadzone')
        end_d = math.hypot(leg1['points'][-1]['x'] - (-2530.0), leg1['points'][-1]['y'] - (-1867.0))
        self.assertGreaterEqual(end_d, worker.VISIBLE_PATROL_HINT_HOSTILE_MIN_SAFE)
        self.assertLessEqual(end_d, worker.VISIBLE_PATROL_HINT_HOSTILE_STANDOFF + 0.1)

        # 2) ANTI-ADD GUARD: a 2nd hostile 3239 standing near the path MUST block mob_deadzone!
        st2 = make_state([
            make_mob('mob_deadzone', 3239, 21, -2530.0, -1867.0),
            make_mob('mob_guard_add', 3239, 21, -2518.0, -1885.0),
        ])
        hint_bl = {}
        leg2, atts2 = worker.plan_visible_patrol_leg(
            st2, here, 1000.0, set(), {}, hint_bl, 10.0,
            hostile=hostile, heading=(0.0, 10.0),
            surface_fn=straight_surface, assess_path_fn=assess_fn,
        )
        self.assertIsNone(leg2)
        self.assertIn('mob_deadzone', hint_bl)
        self.assertTrue(any(a['status'] == 'preflight blocked' for a in atts2))

        # 3) OVER-LEVEL GUARD: an over-level hostile mob is NEVER exempted!
        worker.P['level_band'] = [1, 25]
        st3 = make_state([make_mob('mob_overlv', 3239, 24, -2530.0, -1867.0)])
        leg3, _ = worker.plan_visible_patrol_leg(
            st3, here, 1000.0, set(), {}, {}, 10.0,
            hostile=hostile, heading=(0.0, 10.0),
            surface_fn=straight_surface, assess_path_fn=assess_fn,
        )
        self.assertIsNone(leg3)
        worker.P['level_band'] = [1, 21]

        # 4) OUT-OF-BOUNDS & BLACKLISTED mobs are ignored; isolated forward neutral 3466 is chosen
        st4 = make_state([
            make_mob('mob_oob', 3466, 20, -2625.0, -1900.0),       # outside bounds x < -2615
            make_mob('mob_bl', 3466, 20, -2530.0, -1865.0),        # blacklisted in retry_at
            make_mob('mob_back', 3466, 20, -2530.0, -1940.0),      # 40yd behind
            make_mob('mob_fwd', 3466, 20, -2530.0, -1855.0),       # 45yd straight ahead
        ])
        leg4, _ = worker.plan_visible_patrol_leg(
            st4, here, 1000.0, set(), {'mob_bl': 999.0}, {}, 10.0,
            hostile=hostile, heading=(0.0, 10.0),
            surface_fn=straight_surface, assess_path_fn=assess_fn,
        )
        self.assertIsNotNone(leg4)
        self.assertEqual(leg4['unit']['guid'], 'mob_fwd')
        self.assertLessEqual(
            math.hypot(leg4['points'][-1]['x'] - (-2530.0), leg4['points'][-1]['y'] - (-1855.0)),
            worker.VISIBLE_PATROL_HINT_NEUTRAL_STANDOFF + 0.1,
        )

    def test_level23_real_packet_replay_eliminates_uturn_and_deadzone_with_resident_nav(self):
        nav_bin = ROOT / '.cache/region_nav_resident'
        mmaps = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')
        s1_rpt = ROOT / 'results/pure_network/trial_level23_taurajo_20261129_s1.json'
        s1_pkt = ROOT / 'results/pure_network/agent_wow_bridge_level23_taurajo_20261129_s1.packets.json'
        s3_rpt = ROOT / 'results/pure_network/trial_level23_taurajo_20261129_s3.json'
        s3_pkt = ROOT / 'results/pure_network/agent_wow_bridge_level23_taurajo_20261129_s3.packets.json'
        if not all(p.exists() for p in (nav_bin, mmaps, s1_rpt, s1_pkt, s3_rpt, s3_pkt)):
            self.skipTest('resident nav or level23 real traces not available in this environment')

        from agent_wow_surface_plan import hostile_entries_from_rows, load_world_rows
        from agent_wow_worldstate import IncrementalWorld

        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        spec_path = ROOT / 'data/stages/21_22_barrens_south.json'
        spec = json.loads(spec_path.read_text(encoding='utf-8'))
        worker.configure('replay_l23_test', spec_path, char_guid='9')
        worker.P.update(spec.get('default_flags') or {})
        worker.P['start_level'] = 22
        worker.P['stop_level'] = 23
        hostile = hostile_entries_from_rows(load_world_rows(spec.get('world_rows_file')))

        backend = types.SimpleNamespace(
            drain=lambda: None, cursor=0, self_guid='9',
            _densify=session.PureNetworkBackend._densify,
        )
        nav = obs_nav.ObservedNav(
            backend, nav_bin, mmaps, lambda *a: None,
            persistent=True, min_health_ratio=worker.search_hp_ratio(),
        )
        backend._nav = nav
        try:
            self.assertTrue(nav.warm([-2500.0, -1890.0, 92.0]))

            def replay_frame(rpt_path, pkt_path, move_idx):
                rpt = json.loads(rpt_path.read_text(encoding='utf-8'))
                cap = json.loads(pkt_path.read_text(encoding='utf-8'))
                cur = rpt['moves'][move_idx]['cursor']
                iw = IncrementalWorld(cap['session_id'], '9')
                batch = [p for p in cap['packets'] if p['sequence'] <= cur]
                st = None
                for i in range(0, len(batch), 500):
                    st = iw.apply(batch[i:i + 500])
                st['transport_poll'] = {'caught_up': True}
                st['errors'] = []
                now_ms = batch[-1]['monotonic_ms']
                prev_m = rpt['moves'][move_idx - 1]
                origin = list(prev_m['actual'][:3])
                v_prev = (prev_m['actual'][0] - prev_m['origin'][0], prev_m['actual'][1] - prev_m['origin'][1])
                return st, now_ms, origin, v_prev

            # Case A: s1 move[560] (old: 172.9 deg U-turn with 3239 0.5 deg dead ahead at 31.7yd)
            # Case B: s3 move[44]  (old: 3239 at 31.2yd preflight-blocked 4 spots, forcing 125.6 deg U-turn)
            for rpt_p, pkt_p, mi, expected_entry in [
                (s1_rpt, s1_pkt, 560, 3239),
                (s3_rpt, s3_pkt, 44, 3239),
            ]:
                st, now_ms, origin, v_prev = replay_frame(rpt_p, pkt_p, mi)
                # Baseline scan_candidates (30yd) sees nothing
                self.assertEqual(worker.scan_candidates(st, origin, now_ms, set(), {}, 100.0), [])

                def _sf(a, pt):
                    backend.drain = lambda: st
                    nav.reset()
                    return worker.surface(backend, a, pt)

                def _af(s, here, ps, target=None):
                    opts = {'selected_min': 1} if target else {}
                    return not any(
                        x['blocked']
                        for x in worker.assess(s, here, ps, target, hostile, now_ms, set(), **opts)
                    )

                leg, _ = worker.plan_visible_patrol_leg(
                    st, origin, now_ms, set(), {}, {}, 100.0,
                    hostile=hostile, heading=v_prev, surface_fn=_sf, assess_path_fn=_af,
                )
                self.assertIsNotNone(leg)
                self.assertEqual(leg['target_entry'], expected_entry)
                end_pt = leg['points'][-1]
                end_d = math.hypot(end_pt['x'] - leg['target'][0], end_pt['y'] - leg['target'][1])
                self.assertGreaterEqual(end_d, worker.VISIBLE_PATROL_HINT_HOSTILE_MIN_SAFE)
                self.assertLessEqual(end_d, worker.VISIBLE_PATROL_HINT_HOSTILE_STANDOFF + 0.2)
                # Heading stays forward (< 30 deg), eliminating the 125-173 deg U-turn!
                v_new = (end_pt['x'] - origin[0], end_pt['y'] - origin[1])
                cos_sim = (v_prev[0] * v_new[0] + v_prev[1] * v_new[1]) / (math.hypot(*v_prev) * math.hypot(*v_new))
                self.assertGreater(cos_sim, 0.85)

                # Anti-add negative replay: inject a 2nd hostile 3239 beside the exact Detour leg midpoint -> MUST reject!
                mid = leg['points'][len(leg['points']) // 2]
                st_ambush = dict(st, visible_objects=list(st['visible_objects']) + [{
                    'guid': 'synthetic_ambush_3239', 'type_id': 3, 'entry': 3239, 'rank': 0,
                    'level': 21, 'health': 532, 'max_health': 532,
                    'movement': {'position_xyzo': [mid['x'] + 6.0, mid['y'], mid['z'], 0.0]},
                }])
                def _sf_ambush(a, pt):
                    backend.drain = lambda: st_ambush
                    nav.reset()
                    return worker.surface(backend, a, pt)
                leg_ambush, atts_ambush = worker.plan_visible_patrol_leg(
                    st_ambush, origin, now_ms, set(), {}, {}, 100.0,
                    hostile=hostile, heading=v_prev, surface_fn=_sf_ambush, assess_path_fn=_af,
                )
                self.assertTrue(
                    leg_ambush is None or leg_ambush['unit']['guid'] != leg['unit']['guid'],
                    'hint leg must reject original target when a 2nd hostile mob ambushes the path',
                )
                self.assertTrue(any(a['status'] == 'preflight blocked' for a in atts_ambush))
        finally:
            nav.close()

    def test_bounds_expansion_controller_and_runtime_options(self):
        import leveling_rectangle as lr

        spec_path = ROOT / 'data/stages/21_22_barrens_south.json'
        spec = json.loads(spec_path.read_text(encoding='utf-8'))
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('bexp_unit_test', spec_path, char_guid='9')
        worker.P['_active_bounds_rects'] = None

        cfg_default = worker.normalize_bounds_expansion_config()
        self.assertTrue(cfg_default['enabled'])
        self.assertEqual(cfg_default['selection_mode'], 'priority')
        self.assertEqual([z['id'] for z in cfg_default['zones']], ['east_south_pocket'])

        # Runtime CLI overrides via leveling_rectangle.apply_runtime_options
        def make_args(**overrides):
            base = dict(
                stage_id=None, start_level=None, stop_level=None,
                engage_on_contact_trial=False, bounded_add_trial=False, contact_benchmark_10m=False,
                field_seconds=None, max_kills=None, skip_gray_mobs=False, dynamic_patrol=False,
                patrol_min_spots=None, spot_radius=None, attack_radius=None, spawn_memory_file=None,
                warrior_combat=False, auto_loot=False, no_auto_loot=False,
                auto_town_service=False, no_auto_town_service=False,
                no_in_session_resume=False, max_session_resumes=None, no_stage_defaults=False,
                no_bounds_expansion=False, expand_all_bounds=False, bounds_expansion_dry_seconds=None,
            )
            base.update(overrides)
            return types.SimpleNamespace(**base)

        base_p = dict(spec)
        lr.apply_runtime_options(spec, base_p, make_args(no_bounds_expansion=True))
        self.assertFalse(worker.normalize_bounds_expansion_config(base_p)['enabled'])

        fast_p = dict(spec)
        lr.apply_runtime_options(spec, fast_p, make_args(expand_all_bounds=True, bounds_expansion_dry_seconds=12.0))
        cfg_fast = worker.normalize_bounds_expansion_config(fast_p)
        self.assertTrue(cfg_fast['expand_all'])
        self.assertEqual(cfg_fast['dry_seconds'], 12.0)
        self.assertEqual(cfg_fast['visible_outside_dry_seconds'], 12.0)

        # Controller state transitions: fast visible path, cooldown, kill reset, dry scarcity path, adjacency.
        ctrl = worker.BoundsExpansionController(
            [0, 100, 0, 100],
            {
                'enabled': True,
                'dry_seconds': 35.0,
                'dry_search_steps': 4,
                'visible_outside_dry_seconds': 20.0,
                'visible_outside_dry_steps': 2,
                'step_cooldown_seconds': 30.0,
                'zones': [
                    {'id': 'east', 'rects': [[100, 180, 0, 100]]},
                    {'id': 'far_east', 'rects': [[180, 260, 0, 100]]},  # adjacent only after 'east' unlocks
                    {'id': 'south', 'rects': [[0, 100, -80, 0]]},
                ],
            },
            now=100.0,
        )
        # Only adjacent zones ('east', 'south') are candidates initially; 'far_east' is gated.
        self.assertEqual([z['id'] for z in ctrl.inactive_zones()], ['east', 'south'])
        # Active target blocks expansion even when dry.
        ctrl.note_search_step(found_target=False)
        ctrl.note_search_step(found_target=False)
        self.assertIsNone(ctrl.maybe_expand(125.0, has_active_target=True, visible_by_zone={'east': 2}))
        # Fast path picks the adjacent zone with more visible mobs.
        rec1 = ctrl.maybe_expand(125.0, has_active_target=False, visible_by_zone={'east': 1, 'south': 3})
        self.assertIsNotNone(rec1)
        self.assertEqual(rec1['zone_id'], 'south')
        self.assertEqual(rec1['reason'], 'visible_mob_in_expansion_zone')
        self.assertEqual(len(ctrl.active_rects()), 2)
        # Step cooldown blocks immediate second expansion.
        ctrl.note_search_step(found_target=False)
        ctrl.note_search_step(found_target=False)
        self.assertIsNone(ctrl.maybe_expand(145.0, has_active_target=False, visible_by_zone={'east': 4}))
        # Found target resets dry_search_steps.
        ctrl.note_search_step(found_target=True)
        self.assertEqual(ctrl.dry_search_steps, 0)
        # Kill resets dry clock; after cooldown + general scarcity (35s, 4 steps) expands to 'east'.
        ctrl.note_kill(150.0)
        for _ in range(4):
            ctrl.note_search_step(found_target=False)
        rec2 = ctrl.maybe_expand(186.0, has_active_target=False, visible_by_zone={}, here=[95.0, 50.0, 0.0])
        self.assertIsNotNone(rec2)
        self.assertEqual(rec2['zone_id'], 'east')
        self.assertEqual(rec2['reason'], 'dry_patrol_scarcity')
        # Now 'far_east' becomes adjacent and expand_all unlocks it.
        self.assertEqual([z['id'] for z in ctrl.inactive_zones()], ['far_east'])
        rem = ctrl.expand_all(200.0)
        self.assertEqual([r['zone_id'] for r in rem], ['far_east'])

        # Priority mode (default) picks configured order ('east') even when standing right next to 'south'.
        ctrl_prio = worker.BoundsExpansionController(
            [0, 100, 0, 100],
            {
                'enabled': True, 'selection_mode': 'priority',
                'dry_seconds': 35.0, 'dry_search_steps': 2,
                'zones': [
                    {'id': 'east', 'rects': [[100, 180, 0, 100]]},
                    {'id': 'south', 'rects': [[0, 100, -80, 0]]},
                ],
            },
            now=0.0,
        )
        ctrl_prio.note_search_step(found_target=False)
        ctrl_prio.note_search_step(found_target=False)
        r_prio = ctrl_prio.maybe_expand(40.0, has_active_target=False, visible_by_zone={}, here=[50.0, 2.0, 0.0])
        self.assertEqual(r_prio['zone_id'], 'east')

        # Nearest mode (opt-in) picks geometrically closer 'south'.
        ctrl_near = worker.BoundsExpansionController(
            [0, 100, 0, 100],
            {
                'enabled': True, 'selection_mode': 'nearest',
                'dry_seconds': 35.0, 'dry_search_steps': 2,
                'zones': [
                    {'id': 'east', 'rects': [[100, 180, 0, 100]]},
                    {'id': 'south', 'rects': [[0, 100, -80, 0]]},
                ],
            },
            now=0.0,
        )
        ctrl_near.note_search_step(found_target=False)
        ctrl_near.note_search_step(found_target=False)
        r_near = ctrl_near.maybe_expand(40.0, has_active_target=False, visible_by_zone={}, here=[50.0, 2.0, 0.0])
        self.assertEqual(r_near['zone_id'], 'south')

    def test_count_visible_targets_in_rects_and_multi_rect_escape_corridor(self):
        spec_path = ROOT / 'data/stages/21_22_barrens_south.json'
        spec = json.loads(spec_path.read_text(encoding='utf-8'))
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('bexp_vis_test', spec_path, char_guid='9')
        worker.P.update(spec.get('default_flags') or {})
        worker.P['_active_bounds_rects'] = None

        prim = spec['bounds']
        pocket = spec['bounds_expansion']['zones'][0]['bounds']
        here = [-2560.0, -2045.0, 92.0]

        def mob(guid, entry, lv, x, y, hp=500):
            return {
                'guid': guid, 'type_id': 3, 'entry': entry, 'rank': 0,
                'level': lv, 'health': hp, 'max_health': 500,
                'movement': {'position_xyzo': [x, y, 92.0, 0.0]},
            }

        state = {
            'self': {'guid': '9', 'level': 23, 'health': 1223, 'max_health': 1223, 'in_combat': False},
            'visible_objects': [
                mob('in_primary', 3239, 21, -2565.0, -2050.0),      # already inside primary -> excluded
                mob('in_pocket_1', 3239, 21, -2568.0, -2083.0),     # eligible in east_south_pocket (~39yd)
                mob('in_pocket_2', 3466, 20, -2579.0, -2087.0),     # eligible in east_south_pocket (~46yd)
                mob('in_pocket_gray', 3239, 15, -2570.0, -2090.0),  # gray for lv23 -> excluded
                mob('in_pocket_far', 3239, 21, -2702.0, -2055.0),   # > 75yd away -> excluded
                mob('in_pocket_other', 3424, 21, -2575.0, -2080.0), # non-stage entry -> excluded
            ],
        }
        cnt = worker.count_visible_targets_in_rects(
            state, here, 1000.0, set(), {}, 10.0, [pocket], exclude_rects=[prim],
        )
        self.assertEqual(cnt, 2)

        # Dynamic inside() and multi-rect escape corridor validation.
        self.assertFalse(worker.inside([-2681.0, -2101.0, 95.0]))
        worker.P['_active_bounds_rects'] = [prim, pocket]
        self.assertTrue(worker.inside([-2681.0, -2101.0, 95.0]))
        exp_path = [
            {'x': -2681.0, 'y': -2101.0, 'z': 95.0},
            {'x': -2580.0, 'y': -2080.0, 'z': 92.0},
            {'x': -2500.0, 'y': -2060.0, 'z': 92.4},
            {'x': -2445.0, 'y': -2060.0, 'z': 97.7},
        ]
        self.assertFalse(worker.in_escape_corridor(exp_path, prim, spec['base']['back']))
        self.assertTrue(worker.in_escape_corridor(exp_path, worker.active_bounds_rects(), spec['base']['back']))
        # Stepping stones bridge long cross-zone corridor hops strictly toward target, preferring ~65yd hops.
        stones = worker.choose_patrol_stepping_stones(
            [-2463.6, -1680.3, 92.2],
            [-2621.5, -2118.5, 94.3],
            [
                [-2494.8, -1818.2, 92.6],  # ~141yd -> over max_hop=105
                [-2497.8, -1775.6, 91.7],  # ~101yd -> valid, longer hop
                [-2511.7, -1742.5, 92.0],  # ~79yd -> closer to ideal 65yd hop, low detour
                [-2500.0, -1890.0, 92.0],  # ~213yd -> over max_hop
                [-2465.0, -1690.0, 92.0],  # < 25yd -> too close
                [-2450.0, -1640.0, 92.0],  # wrong direction (further from target)
            ],
        )
        self.assertEqual(len(stones), 2)
        self.assertEqual(stones[0], [-2511.7, -1742.5, 92.0])
        self.assertEqual(stones[1], [-2497.8, -1775.6, 91.7])
        worker.P['_active_bounds_rects'] = None

    def test_neighbor_policy_covers_south_barrens_lv22_24_beasts(self):
        from agent_wow_neighbor_policy import evaluate

        rows = {
            3238: {'entry': 3238, 'faction': 14, 'rank': 0},
            3249: {'entry': 3249, 'faction': 14, 'rank': 0},
            4128: {'entry': 4128, 'faction': 38, 'rank': 0},
        }
        here = [-3520.0, -2260.0, 92.2]
        target = {'guid': 'tgt', 'entry': 3238, 'level': 23, 'position': [-3517.0, -2260.0, 92.2]}
        # Neighbors at 24yd away (> aggro 17+3=20yd for lv24 player) must NOT trigger unreviewed 30yd block!
        state = {
            'self': {'guid': '9', 'level': 24, 'health': 1253, 'max_health': 1253},
            'visible_objects': [
                {'guid': 'n1', 'type_id': 3, 'entry': 3238, 'level': 23, 'rank': 0, 'health': 600,
                 'movement': {'position_xyzo': [-3496.0, -2260.0, 92.2, 0.0]}},
                {'guid': 'n2', 'type_id': 3, 'entry': 3249, 'level': 24, 'rank': 0, 'health': 620,
                 'movement': {'position_xyzo': [-3545.0, -2260.0, 92.2, 0.0]}},
                {'guid': 'n3', 'type_id': 3, 'entry': 4128, 'level': 23, 'rank': 0, 'health': 600,
                 'movement': {'position_xyzo': [-3520.0, -2236.0, 92.2, 0.0]}},
                # Close same-faction 3238 at 10yd MUST still block!
                {'guid': 'n_close', 'type_id': 3, 'entry': 3238, 'level': 23, 'rank': 0, 'health': 600,
                 'movement': {'position_xyzo': [-3510.0, -2260.0, 92.2, 0.0]}},
            ],
        }
        recs = {r['neighbor']: r for r in evaluate(state, target, here, 1000.0, rows, set(), True)}
        self.assertFalse(recs['n1']['blocked'])
        self.assertFalse(recs['n2']['blocked'])
        self.assertFalse(recs['n3']['blocked'])
        self.assertTrue(recs['n_close']['blocked'])

    def test_stationary_anchor_pre_retreat_hamstring_blocked_and_sb_tail_valid(self):
        anchor = [-3640.0, -2260.0, 92.22746]
        # 1) Never cast pre_retreat Hamstring when stationary at safe_anchor (sb_smoke_20261201_s1 fix)
        self.assertFalse(worker.should_cast_pre_retreat_hamstring(anchor, anchor, in_combat=True))
        self.assertFalse(worker.should_cast_pre_retreat_hamstring([-3638.5, -2260.0, 92.22746], anchor, in_combat=True))
        self.assertFalse(worker.should_cast_pre_retreat_hamstring([-3540.0, -2300.0, 95.0], anchor, in_combat=False))
        self.assertFalse(worker.should_cast_pre_retreat_hamstring([-3540.0, -2300.0, 95.0], anchor, in_combat=None))
        self.assertTrue(worker.should_cast_pre_retreat_hamstring([-3540.0, -2300.0, 95.0], anchor, in_combat=True))

        # 2) Verify 24_26_barrens_south_beasts.json has a valid 150+ yd Detour guard_retreat_tail
        p24 = ROOT / 'data/stages/24_26_barrens_south_beasts.json'
        spec = json.loads(p24.read_text(encoding='utf-8'))
        to_r, from_r = worker.resolve_guard_retreat_tail(spec)
        self.assertIsNotNone(to_r)
        self.assertIsNotNone(from_r)
        self.assertLessEqual(math.dist(to_r[0], spec['base']['login_anchor']), 0.05)
        self.assertLessEqual(math.dist(to_r[-1], from_r[0]), 0.05)
        self.assertLessEqual(math.dist(from_r[-1], spec['base']['login_anchor']), 0.05)
        tail_len = sum(math.dist(a, b) for a, b in zip(to_r, to_r[1:]))
        self.assertGreaterEqual(tail_len, 150.0)
        m = worker.escape_geometry_metrics(spec['base']['back'], spec['base']['back'][0], spec['base']['login_anchor'])
        self.assertFalse(m['crooked'])
        self.assertFalse(m['bloated'])

    def test_corpse_recovery_follow_detour_corridor_exact_anchor(self):
        import corpse_recovery_run as cr

        corridor = [[float(i * 4), 0.0, 92.0] for i in range(15)]  # 56 yards -> 2 chunks
        state = {'self': {'health': 600, 'max_health': 1253, 'ghost': False, 'in_combat': False}}
        sent = []

        class FakeBackend:
            submitted_position = [0.0, 0.0, 92.0]
            current_position = [0.0, 0.0, 92.0]
            observed_position = [0.0, 0.0, 92.0]
            cursor = 10

            def drain(self):
                return state

            def rpc(self, method, params):
                self.cursor += 1
                sent.append((method, len(params['points'])))
                end = params['points'][-1]
                return {'result': {'submittedPosition': [end['x'], end['y'], end['z'], 0.0]}}

        b = FakeBackend()
        moves, landed = cr.follow_detour_corridor(b, corridor, phase='living_retreat', require_alive=True)
        self.assertEqual(len(moves), 2)
        self.assertEqual(landed, corridor[-1])
        self.assertEqual(math.dist(landed, corridor[-1]), 0.0)
        self.assertTrue(all(m == 'bridge.follow_path' for m, _ in sent))

    def test_unguarded_refuge_tail_triggers_self_defense_and_returns_to_anchor(self):
        anchor = [-3640.0, -2260.0, 92.22746]
        refuge = [-3660.0, -2440.0, 90.59795]
        to_ref = [anchor, [-3650.0, -2350.0, 92.0], refuge]
        from_ref = [refuge, [-3650.0, -2350.0, 92.0], anchor]

        # 1) Verify stage JSON options parsed cleanly for unguarded south beasts vs guarded Taurajo
        spec24 = json.loads((ROOT / 'data/stages/24_26_barrens_south_beasts.json').read_text(encoding='utf-8'))
        opts24 = worker.guard_retreat_tail_options(spec24)
        self.assertFalse(opts24['guarded'])
        self.assertEqual(opts24['settle_seconds'], 10.0)
        self.assertTrue(opts24['allow_self_defense'])
        spec21 = json.loads((ROOT / 'data/stages/21_22_barrens_south.json').read_text(encoding='utf-8'))
        opts21 = worker.guard_retreat_tail_options(spec21)
        self.assertTrue(opts21['guarded'])

        # 2) Simulate sb_smoke_r2 persistent 3238 chaser at unguarded refuge:
        #    Combat stays True through to_refuge, chaser walks into melee at refuge,
        #    defend_at_refuge kills chaser, combat clears, and character walks back to anchor!
        pos = [list(anchor)]
        t = [0.0]
        mob_hp = [250]
        mob_dist = [40.0]
        moves = []

        def drain():
            alive = mob_hp[0] > 0
            # Chaser walks into melee once we stop at refuge
            if pos[0] == refuge and mob_dist[0] > 3.3:
                mob_dist[0] = max(3.3, mob_dist[0] - 20.0)
            mob_pos = [pos[0][0] + mob_dist[0], pos[0][1], pos[0][2]]
            return {
                'self': {'guid': '9', 'health': 760 if alive else 710, 'max_health': 1253, 'ghost': False, 'in_combat': alive},
                'visible_objects': ([{
                    'guid': 'mob3238', 'type_id': 3, 'entry': 3238, 'level': 23,
                    'health': mob_hp[0], 'max_health': 618, 'in_combat': alive, 'target_guid': '9',
                    'movement': {'position_xyzo': mob_pos + [0.0]},
                }] if alive else []),
                'event_log': ([{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'mob3238', 'target_guid': '9'}}] if alive else []),
            }

        def follow(chunk):
            dest = [chunk[-1]['x'], chunk[-1]['y'], chunk[-1]['z']]
            t[0] += 4.0
            return {'result': {'submittedPosition': dest + [0.0]}}

        def fake_fight(_rpc, _drain, guid, _here, _now_ms, **_kw):
            self.assertEqual(guid, 'mob3238')
            mob_hp[0] = 0
            t[0] += 4.0
            return {'outcome': 'target_dead'}, _drain()

        def defend_cb():
            return worker.defend_at_refuge(
                self_guid='9',
                get_pos=lambda: pos[0],
                drain_fn=drain,
                rpc_fn=lambda m, p: {'result': {}},
                stream_now_fn=lambda: t[0] * 1000.0,
                fight_fn=fake_fight,
                estimated_position_fn=lambda u, _ms: (u['movement']['position_xyzo'][:3], 'fix'),
                clock=lambda: t[0],
                sleep=lambda s: t.__setitem__(0, t[0] + s),
            )

        rec = worker.retreat_through_guard_tail(
            to_refuge=to_ref,
            from_refuge=from_ref,
            safe_anchor=anchor,
            self_guid='9',
            get_pos=lambda: pos[0],
            set_pos=lambda land: pos.__setitem__(0, list(land[:3])),
            drain_fn=drain,
            follow_path_fn=follow,
            record_move_fn=lambda ph, o, ch, act: moves.append((ph, act)),
            settle_seconds=10.0,
            guarded=False,
            defend_fn=defend_cb,
            estimated_position_fn=lambda u, _ms: (u['movement']['position_xyzo'][:3], 'fix'),
            stream_now_fn=lambda: t[0] * 1000.0,
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        self.assertEqual(rec['status'], 'cleared_and_returned')
        self.assertTrue(rec['cleared_combat'])
        self.assertTrue(rec['returned_to_anchor'])
        self.assertEqual(rec['refuge_defense']['kills'], 1)
        self.assertTrue(rec['refuge_defense']['cleared_combat'])
        self.assertEqual(pos[0], anchor)

    def test_guard_retreat_tail_accepts_surface_snapped_z_and_rejects_xy_drift(self):
        anchor = [-3640.0, -2260.0, 91.9335]
        mid = [-3649.84009, -2319.04004, 91.95937]
        end = [-3660.0, -2440.0, 90.59795]
        to_ref = [anchor, mid, end]
        from_ref = [end, mid, anchor]
        pos = [list(anchor)]
        t = [100.0]
        step_n = [0]
        last_solved = [None]

        def drain():
            in_c = step_n[0] < 2
            return {
                'self': {'guid': '14', 'health': 588, 'max_health': 914, 'ghost': False, 'in_combat': in_c},
                'visible_objects': [],
                'event_log': [],
            }

        def follow(chunk):
            step_n[0] += 1
            raw_end = [chunk[-1]['x'], chunk[-1]['y'], chunk[-1]['z']]
            # Simulate real Barrens plain terrain Z snap (-0.2913 yd vs Detour MMAP Z) on mid-tail chunks
            snapped = [raw_end[0], raw_end[1], raw_end[2] - 0.2913] if math.hypot(raw_end[0] - anchor[0], raw_end[1] - anchor[1]) > 1.0 else list(raw_end)
            last_solved[0] = {'solved': True, 'had_fall': False, 'endpoint': list(snapped)}
            t[0] += 3.0
            return {'result': {'submittedPosition': snapped + [0.0]}}

        rec = worker.retreat_through_guard_tail(
            to_refuge=to_ref,
            from_refuge=from_ref,
            safe_anchor=anchor,
            self_guid='14',
            get_pos=lambda: pos[0],
            set_pos=lambda land: pos.__setitem__(0, list(land[:3])),
            drain_fn=drain,
            follow_path_fn=follow,
            get_last_solved_info_fn=lambda: last_solved[0],
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        self.assertEqual(rec['status'], 'cleared_and_returned')
        self.assertTrue(rec['cleared_combat'])
        self.assertTrue(rec['returned_to_anchor'])
        self.assertLessEqual(math.dist(pos[0], anchor), 0.01)

        # Genuine XY drift must still fail hard and retain owner
        pos2 = [list(anchor)]
        def follow_xy_drift(chunk):
            raw_end = [chunk[-1]['x'], chunk[-1]['y'], chunk[-1]['z']]
            drifted = [raw_end[0] + 1.5, raw_end[1], raw_end[2]]
            last_solved[0] = {'solved': True, 'had_fall': False, 'endpoint': list(drifted)}
            return {'result': {'submittedPosition': drifted + [0.0]}}

        with self.assertRaises(RuntimeError) as ctx:
            worker.retreat_through_guard_tail(
                to_refuge=to_ref,
                from_refuge=from_ref,
                safe_anchor=anchor,
                self_guid='14',
                get_pos=lambda: pos2[0],
                set_pos=lambda land: pos2.__setitem__(0, list(land[:3])),
                drain_fn=lambda: {'self': {'guid': '14', 'health': 588, 'max_health': 914, 'ghost': False, 'in_combat': True}, 'visible_objects': [], 'event_log': []},
                follow_path_fn=follow_xy_drift,
                get_last_solved_info_fn=lambda: last_solved[0],
                clock=lambda: 100.0,
                sleep=lambda s: None,
            )
        self.assertIn('partial guard refuge endpoint', str(ctx.exception))

    def test_plus1_mob_clearance_and_no_voluntary_overlevel_pull(self):
        old_p = dict(worker.P)
        try:
            worker.P.update(entries=[3818, 3825], level_band=[24, 28], start_level=27, skip_gray_mobs=True)
            wolf28 = {'guid': 'w28', 'type_id': 3, 'entry': 3825, 'level': 28, 'rank': 0, 'health': 700,
                      'movement': {'position_xyzo': [2024.0, -2260.0, 106.0, 0.0]}}
            mob29 = {'guid': 'm29', 'type_id': 3, 'entry': 3825, 'level': 29, 'rank': 0, 'health': 800,
                     'movement': {'position_xyzo': [2030.0, -2260.0, 106.0, 0.0]}}
            # At lv27 with level_band=[24,28]: +1 lv28 wolf is allowed (within hi and <= cur_lv+1),
            # while +2 lv29 is still forbidden voluntarily even if level_band widened.
            self.assertTrue(worker.candidate_identity(wolf28, defending=False, player_level=27))
            worker.P['level_band'] = [24, 29]
            self.assertFalse(worker.candidate_identity(mob29, defending=False, player_level=27))
            self.assertTrue(worker.candidate_identity(mob29, defending=True, player_level=27))
            worker.P['level_band'] = [24, 28]
            # Field guard: default max_defend_level_delta=2 uses real aggro envelope for +1/+2 (not 35yd panic),
            # while +3 (lv30) or elite enforces 35yd danger buffer; explicit max_defend_level_delta=1 restores 35yd for +2.
            mob30 = {'guid': 'm30', 'type_id': 3, 'entry': 3825, 'level': 30, 'rank': 0, 'health': 900,
                     'movement': {'position_xyzo': [2030.0, -2260.0, 106.0, 0.0]}}
            st = {
                'transport_poll': {'caught_up': True},
                'self': {'guid': '9', 'level': 27},
                'visible_objects': [wolf28, mob29, mob30],
            }
            here = [2000.0, -2260.0, 106.0]
            res = {r['guid']: r for r in worker.assess(st, here, [{'x': 2000.0, 'y': -2260.0, 'z': 106.0}], None, {3825}, 1000.0, set())}
            self.assertFalse(res['w28']['blocked'])
            self.assertFalse(res['m29']['blocked'])
            self.assertTrue(res['m30']['blocked'])
            res_d1 = {r['guid']: r for r in worker.assess(st, here, [{'x': 2000.0, 'y': -2260.0, 'z': 106.0}], None, {3825}, 1000.0, set(), max_defend_level_delta=1)}
            self.assertTrue(res_d1['m29']['blocked'])
            wolf28['movement']['position_xyzo'][0] = 2021.0
            res2 = {r['guid']: r for r in worker.assess(st, here, [{'x': 2000.0, 'y': -2260.0, 'z': 106.0}], None, {3825}, 1000.0, set())}
            self.assertTrue(res2['w28']['blocked'])
            # Selected target exemption allows approaching lv28 when selected_max=28, never lv29
            res_tgt = worker.assess(st, here, [{'x': 2020.0, 'y': -2260.0, 'z': 106.0}], wolf28, {3825}, 1000.0, set(), selected_min=24, selected_max=28)
            self.assertNotIn('w28', {r['guid'] for r in res_tgt})
            res_tgt29 = worker.assess(st, here, [{'x': 2029.0, 'y': -2260.0, 'z': 106.0}], mob29, {3825}, 1000.0, set(), selected_min=24, selected_max=29)
            self.assertTrue(any(r['guid'] == 'm29' and r['blocked'] for r in res_tgt29))
        finally:
            worker.P.clear()
            worker.P.update(old_p)

    def test_select_safe_blocker_to_engage_promotes_isolated_legal_and_rejects_unsafe(self):
        old_p = dict(worker.P)
        old_route = dict(worker.route)
        try:
            worker.P.clear()
            worker.P.update({
                'bounds': [-3630.0, -3350.0, -3150.0, -2780.0],
                'entries': [4343, 4347, 4412],
                'level_band': [34, 40],
                'start_level': 37,
                'stop_level': 40,
                'max_target_level_delta': 2,
                'max_defend_level_delta': 2,
                'attack_radius': 30.0,
                'skip_gray_mobs': True,
                'engage_on_contact_trial': True,
            })
            worker.route.clear()
            here = [-3500.0, -2950.0, 35.0]
            hostile = {4343, 4347, 4412, 9999}

            def mk_mob(guid, entry, lv, x, y, *, rank=0, hp=1500, target_guid='0'):
                return {
                    'guid': guid, 'type_id': 3, 'entry': entry, 'rank': rank,
                    'level': lv, 'health': hp, 'max_health': hp,
                    'target_guid': target_guid, 'in_combat': target_guid != '0',
                    'movement': {'position_xyzo': [x, y, 35.0, 0.0]},
                }

            def mk_blk(mob, dist):
                return {
                    'guid': mob['guid'], 'entry': mob['entry'], 'level': mob['level'],
                    'rank': mob['rank'], 'fightable': mob['rank'] == 0 and mob['level'] <= 39,
                    'high_danger': mob['rank'] > 0 or mob['level'] > 39,
                    'current_player_distance': dist, 'path_distance': 12.0, 'blocked': True,
                }

            def mk_st(mobs, *, hp=2000, max_hp=2085, lv=37, in_combat=False):
                return {
                    'self': {'guid': '9', 'level': lv, 'health': hp, 'max_health': max_hp, 'in_combat': in_combat, 'ghost': False},
                    'transport_poll': {'caught_up': True},
                    'errors': [],
                    'visible_objects': mobs,
                    'event_log': [],
                }

            # 1) Single isolated legal blocker inside attack_radius (25yd) -> promoted directly
            m_ok = mk_mob('m_ok', 4343, 38, -3500.0, -2925.0)
            res = worker.select_safe_blocker_to_engage(
                mk_st([m_ok]), here, [mk_blk(m_ok, 25.0)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            )
            self.assertIsNotNone(res)
            self.assertEqual(res['unit']['guid'], 'm_ok')
            self.assertTrue(res['in_attack_range'])

            # 2) Single isolated legal blocker in 30..42yd deadzone (34yd) -> promoted for step-in
            m_mid = mk_mob('m_mid', 4347, 38, -3500.0, -2916.0)
            res_mid = worker.select_safe_blocker_to_engage(
                mk_st([m_mid]), here, [mk_blk(m_mid, 34.0)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            )
            self.assertIsNotNone(res_mid)
            self.assertFalse(res_mid['in_attack_range'])
            self.assertAlmostEqual(res_mid['distance'], 34.0, places=1)

            # 3) Non-target hostile mob -> REJECTED
            m_nontgt = mk_mob('m_nt', 9999, 37, -3500.0, -2925.0)
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_nontgt]), here, [mk_blk(m_nontgt, 25.0)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))

            # A configured alternate spawn can be cleared as a blocker, but
            # remains invisible to the ordinary hunting scan and cannot be
            # promoted if it is crowded or outside the attack radius.
            worker.P['isolated_blocker_entries'] = [9999]
            opts = dict(clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550)
            self.assertFalse(worker.scan_candidates(mk_st([m_nontgt]), here, 1000., set(), {}, 10.))
            alternate = worker.select_safe_blocker_to_engage(
                mk_st([m_nontgt]), here, [mk_blk(m_nontgt, 25.0)], 1000., **opts,
            )
            self.assertEqual(alternate['unit']['guid'], 'm_nt')
            neighbor = mk_mob('near_alt', 4343, 37, -3490., -2925.)
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_nontgt, neighbor]), here, [mk_blk(m_nontgt, 25.)], 1000., **opts,
            ))
            far_alt = mk_mob('far_alt', 9999, 37, -3500., -2916.)
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([far_alt]), here, [mk_blk(far_alt, 34.)], 1000., **opts,
            ))
            worker.P.pop('isolated_blocker_entries')

            # 4) Elite blocker -> REJECTED
            m_elite = mk_mob('m_el', 4343, 37, -3500.0, -2925.0, rank=1)
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_elite]), here, [mk_blk(m_elite, 25.0)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))

            # 5) Over-delta level blocker (lv40 vs lv37 with delta=2) -> REJECTED
            m_hi = mk_mob('m_hi', 4343, 40, -3500.0, -2925.0)
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_hi]), here, [mk_blk(m_hi, 25.0)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))

            # 6) Multi-blocker pack (2 blockers) -> REJECTED
            m_b2 = mk_mob('m_b2', 4343, 37, -3495.0, -2925.0)
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_ok, m_b2]), here, [mk_blk(m_ok, 25.0), mk_blk(m_b2, 25.5)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))

            # 7) Nearby hostile add around blocker position -> REJECTED (both crowd check & neighbor_eval_fn)
            m_add = mk_mob('m_add', 4343, 37, -3488.0, -2925.0)  # 12yd from m_ok
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_ok, m_add]), here, [mk_blk(m_ok, 25.0)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_ok]), here, [mk_blk(m_ok, 25.0)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
                neighbor_eval_fn=lambda *a, **kw: [{'blocked': True, 'neighbor': 'x'}],
            ))

            # 8) Low HP (below target_engage_min_ratio) -> REJECTED
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_ok], hp=900, max_hp=2085), here, [mk_blk(m_ok, 25.0)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))

            # 9) Hard-blacklisted (approach_plan_rejected / neighbor_risk_rejected) -> REJECTED; unlockable -> ALLOWED
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_ok]), here, [mk_blk(m_ok, 25.0)], 1000.0,
                retry_at={'m_ok': 50.0}, retry_reasons={'m_ok': 'approach_plan_rejected'},
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))
            self.assertIsNotNone(worker.select_safe_blocker_to_engage(
                mk_st([m_ok]), here, [mk_blk(m_ok, 25.0)], 1000.0,
                retry_at={'m_ok': 50.0}, retry_reasons={'m_ok': 'target_left_melee'},
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))

            # 10) Blocker engage cooldown active or out-of-bounds -> REJECTED
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_ok]), here, [mk_blk(m_ok, 25.0)], 1000.0,
                blocker_engage_cooldown={'m_ok': 25.0},
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))
            m_oob = mk_mob('m_oob', 4343, 37, -3700.0, -2950.0)
            self.assertIsNone(worker.select_safe_blocker_to_engage(
                mk_st([m_oob]), here, [mk_blk(m_oob, 25.0)], 1000.0,
                clock=10.0, hostile=hostile, self_guid='9', combat_floor_hp=550,
            ))
        finally:
            worker.P.clear()
            worker.P.update(old_p)
            worker.route.clear()
            worker.route.update(old_route)

    def test_plan_visible_patrol_leg_exempts_legal_plus_one_target_when_healthy(self):
        old_p = dict(worker.P)
        old_route = dict(worker.route)
        try:
            worker.P.clear()
            worker.P.update({
                'bounds': [-3630.0, -3350.0, -3150.0, -2780.0],
                'entries': [4343, 4347],
                'level_band': [34, 40],
                'start_level': 37,
                'stop_level': 40,
                'max_target_level_delta': 2,
                'max_defend_level_delta': 2,
                'attack_radius': 30.0,
                'preferred_scan_radius': 30.0,
                'reviewed_contact': True,
                'database_targets': True,
                'engage_on_contact_trial': True,
                'visible_patrol_hint_standoff': 21.5,
            })
            worker.route.clear()
            here = [-3500.0, -2950.0, 35.0]
            hostile = {4343, 4347}

            def straight_surface(a, b):
                steps = max(2, int(math.hypot(b[0] - a[0], b[1] - a[1]) / 1.0))
                return [
                    {'x': a[0] + (b[0] - a[0]) * i / steps, 'y': a[1] + (b[1] - a[1]) * i / steps, 'z': 35.0}
                    for i in range(steps + 1)
                ]

            def assess_fn(st, origin, ps, target=None):
                opts = {'max_level_delta': 2, 'max_defend_level_delta': 2, 'selected_min': 34, 'selected_max': 40} if target else {'max_level_delta': 2, 'max_defend_level_delta': 2}
                return not any(x['blocked'] for x in worker.assess(st, origin, ps, target, hostile, 1000.0, set(), **opts))

            mob38 = {
                'guid': 'm38', 'type_id': 3, 'entry': 4343, 'rank': 0,
                'level': 38, 'health': 1500, 'max_health': 1500,
                'movement': {'position_xyzo': [-3500.0, -2917.5, 35.0, 0.0]},
            }
            st_ok = {
                'self': {'guid': '9', 'level': 37, 'health': 2000, 'max_health': 2085, 'in_combat': False, 'ghost': False},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [mob38],
                'event_log': [],
            }
            leg_ok, _ = worker.plan_visible_patrol_leg(
                st_ok, here, 1000.0, set(), {}, {}, 10.0,
                hostile=hostile, heading=(0.0, 10.0),
                surface_fn=straight_surface, assess_path_fn=assess_fn,
            )
            self.assertIsNotNone(leg_ok)
            self.assertEqual(leg_ok['unit']['guid'], 'm38')
            self.assertIsNotNone(leg_ok['assess_target'])
            self.assertEqual(leg_ok['assess_target']['guid'], 'm38')

            # Low HP (<60% for +1 mob) must NOT exempt lv38 target
            st_low = dict(st_ok, self=dict(st_ok['self'], health=900))
            leg_low, _ = worker.plan_visible_patrol_leg(
                st_low, here, 1000.0, set(), {}, {}, 10.0,
                hostile=hostile, heading=(0.0, 10.0),
                surface_fn=straight_surface, assess_path_fn=assess_fn,
            )
            self.assertIsNone(leg_low)
        finally:
            worker.P.clear()
            worker.P.update(old_p)
            worker.route.clear()
            worker.route.update(old_route)

    def test_prune_escape_self_loops_and_compact_escape_collapse_sw_loops(self):
        import math
        anchor = [-7168.0, -3778.0, 8.46]

        def line_pts(a, b, step=1.0):
            d = math.dist(a, b)
            n = max(1, int(math.ceil(d / step)))
            return [[a[j] + (b[j] - a[j]) * i / n for j in range(3)] for i in range(n + 1)]

        p0 = [-7380.0, -3702.0, 9.4]
        p_east = [-7331.0, -3749.0, 10.0]
        p_west = [-7420.0, -3754.0, 10.2]
        p_north = [-7345.0, -3553.0, 7.1]
        p_goal = [-7065.0, -3600.0, 9.7]
        # Construct an escape trail with 3 nested back-and-forth loops inside south_west_flats
        # that revisit near p0 before heading north -> goal -> anchor.
        loop_raw = (
            line_pts(p0, p_east)
            + line_pts(p_east, p_west)[1:]
            + line_pts(p_west, p0)[1:]
            + line_pts(p0, p_east)[1:]
            + line_pts(p_east, p_west)[1:]
            + line_pts(p_west, [-7380.8, -3702.6, 9.45])[1:]
            + line_pts([-7380.8, -3702.6, 9.45], p_north)[1:]
            + line_pts(p_north, p_goal)[1:]
            + line_pts(p_goal, anchor)[1:]
        )
        loop_pts = [dict(zip(('x', 'y', 'z'), p)) for p in loop_raw]
        pruned = worker.prune_escape_self_loops(loop_pts, p0, anchor, match_tol=1.5)
        self.assertIsNotNone(pruned)
        self.assertLess(len(pruned), len(loop_pts) - 300)
        self.assertTrue(worker.validate_escape_points(pruned, p0, anchor))
        m_before = worker.escape_geometry_metrics(loop_pts, p0, anchor)
        m_after = worker.escape_geometry_metrics(pruned, p0, anchor)
        self.assertGreaterEqual(m_before['sharp_turns'], 3)
        self.assertEqual(m_after['sharp_turns'], 0)
        self.assertLess(m_after['length'], m_before['length'] - 350.0)

        esc = {'origin': list(p0), 'points': loop_pts, 'safe_anchor': list(anchor), 'source': 'test_loop'}
        rebound, info = worker.compact_escape(esc, p0, anchor, {}, lambda st, orig, ps: True, [])
        self.assertIsNotNone(info)
        self.assertEqual(info['source'], 'self_loop_pruned_escape')
        self.assertLess(info['after_len'], info['before_len'] - 300)
        self.assertTrue(worker.validate_escape_points(rebound['points'], p0, anchor))

    def test_tanaris_south_west_flats_retreat_monotonic_and_bera_safe(self):
        import math
        stage_path = ROOT / 'data/stages/40_44_tanaris_gadgetzan.json'
        spec = json.loads(stage_path.read_text(encoding='utf-8'))
        bounds = [spec['bounds']] + [r for z in (spec.get('bounds_expansion') or {}).get('zones', []) for r in z.get('rects', [])]
        back = spec['base']['back']
        anchor = spec['base']['login_anchor']
        bera = [-7224.87, -3738.21, 8.48369]

        reviewed = worker.build_reviewed_node_returns(spec)
        sw_sources = [r['source'] for r in reviewed if 'sw_' in r['source'] or 'core_west_direct' in r['source']]
        self.assertGreaterEqual(len(sw_sources), 6)
        for item in reviewed:
            if 'sw_' in item['source'] or 'core_west_direct' in item['source']:
                min_bera = min(math.hypot(p[0] - bera[0], p[1] - bera[1]) for p in item['path'])
                self.assertGreaterEqual(min_bera, 58.0, msg=f"{item['source']} min_bera={min_bera}")

        def line_pts(a, b, step=1.5):
            d = math.dist(a, b)
            n = max(1, int(math.ceil(d / step)))
            return [[a[j] + (b[j] - a[j]) * i / n for j in range(3)] for i in range(n + 1)]

        class FakeCorridorNav:
            persistent = True
            def reset(self):
                pass
            def ground_escape(self, x, y, z, *, timeout=0.12):
                return None
            def query_escape(self, a, b, *, timeout=0.25):
                samples = line_pts(a, b)
                if not worker.in_escape_corridor(samples, bounds, back):
                    raise RuntimeError('nav path unavailable: surface walk left planned corridor')
                return {'status': 'PASS', 'surface_samples': samples}
            def __call__(self, a, b):
                return self.query_escape(a, b)

        st = {
            'self': {'guid': '9', 'level': 40, 'health': 1800, 'max_health': 2219, 'ghost': False, 'in_combat': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [],
            'event_log': [],
        }
        bk = types.SimpleNamespace(_nav=FakeCorridorNav(), _densify=session.PureNetworkBackend._densify)

        for origin in ([-7380.4443, -3702.2534, 9.35191], [-7412.7295, -3682.6665, 10.04806]):
            targets = worker.escape_shortcut_targets(origin, anchor, back, reviewed, None, bounds=bounds)
            self.assertTrue(targets)
            # In-corridor reviewed targets must be ranked ahead of cross-wall direct_anchor/back_node_*
            self.assertTrue(targets[0]['in_corridor'])
            self.assertNotEqual(targets[0]['source'], 'direct_anchor')

            # Build a multi-loop bad escape starting at origin -> west -> east -> west -> north -> back
            bad_raw = (
                line_pts(origin, [-7331.2, -3749.3, 10.0])
                + line_pts([-7331.2, -3749.3, 10.0], [-7420.5, -3754.5, 10.5])[1:]
                + line_pts([-7420.5, -3754.5, 10.5], [-7331.2, -3749.3, 10.0])[1:]
                + line_pts([-7331.2, -3749.3, 10.0], [-7420.5, -3754.5, 10.5])[1:]
                + line_pts([-7420.5, -3754.5, 10.5], [-7345.91016, -3553.34009, 7.06241])[1:]
                + line_pts([-7345.91016, -3553.34009, 7.06241], spec['base']['goal'])[1:]
                + back[1:]
            )
            bad_esc = {
                'origin': list(origin),
                'points': [dict(zip(('x', 'y', 'z'), p)) for p in bad_raw],
                'safe_anchor': list(anchor),
                'source': 'bad_sw_loop',
            }
            rebound, info = worker.straighten_escape(
                escape=bad_esc,
                actual=origin,
                anchor=anchor,
                bounds=bounds,
                route_back=back,
                reviewed_returns=reviewed,
                state=st,
                hostile=set(),
                self_guid='9',
                now=1000,
                backend=bk,
                emergency=True,
                use_emergency_nav=True,
                max_targets=8,
                wall_budget=0.40,
                query_timeout=0.22,
            )
            self.assertIsNotNone(info)
            self.assertEqual(info['after_sharp_turns'], 0)
            self.assertLess(info['after_yards'], 800.0)
            self.assertTrue(worker.validate_escape_points(rebound['points'], origin, anchor))
            self.assertTrue(worker.in_escape_corridor(rebound['points'], bounds, back))
            min_bera = min(math.hypot(p['x'] - bera[0], p['y'] - bera[1]) for p in rebound['points'])
            self.assertGreaterEqual(min_bera, 58.0)

    def test_azshara_reviewed_returns_straighten_expansion_and_core_escapes_clear_of_elites(self):
        import math
        stage_path = ROOT / 'data/stages/44_48_azshara_valormok.json'
        spec = json.loads(stage_path.read_text(encoding='utf-8'))
        bounds = [spec['bounds']] + [r for z in (spec.get('bounds_expansion') or {}).get('zones', []) for r in z.get('rects', [])]
        back = spec['base']['back']
        anchor = spec['base']['login_anchor']

        # Verify v4+ behavioral parameter alignment
        self.assertEqual(spec['max_defend_level_delta'], 4)
        self.assertEqual(spec['multi_attacker_max_level_delta'], 3)
        self.assertEqual(spec['multi_attacker_engage_min_ratio'], 0.4)
        self.assertEqual(
            spec['single_attacker_engage_ratios'],
            {'<=-2': 0.45, '-1': 0.5, '0': 0.55, '1': 0.6, '2': 0.65, '3': 0.72, '4': 0.8},
        )
        self.assertEqual(spec['incoming_pending_timeout_seconds'], 2.5)
        self.assertEqual(spec['incoming_reconcile_wait_seconds'], 4.5)

        # Key elite patrol points: 6148 Cliff Walker (northern & southern patrol loops) + 6648 Antilos
        elites = [
            (3569.93, -4232.93),
            (3566.46, -4217.67),
            (3561.77, -4243.10),
            (3553.63, -4248.36),
            (3522.12, -4130.09),
            (3404.35, -4291.10),
            (3648.12, -4719.37),
            (3512.53, -4118.76),
            (3599.77, -4832.19),
            (3603.98, -4816.32),
            (3606.49, -4844.25),
            (3624.93, -4698.48),
        ]
        sirens = [
            (3480.20, -5021.99),
            (3549.36, -5025.41),
            (3442.41, -5049.36),
            (3583.13, -5052.05),
            (3355.06, -5078.16),
        ]

        reviewed = worker.build_reviewed_node_returns(spec)
        stage_reviewed = [
            r for r in reviewed
            if r['source'].startswith(('reviewed_core_', 'reviewed_nm_', 'reviewed_nw_', 'reviewed_eld_a_', 'reviewed_eld_a2_'))
        ]
        self.assertGreaterEqual(sum(1 for r in stage_reviewed if r['source'].startswith('reviewed_core_')), 4)
        self.assertGreaterEqual(sum(1 for r in stage_reviewed if r['source'].startswith('reviewed_nm_')), 4)
        self.assertGreaterEqual(sum(1 for r in stage_reviewed if r['source'].startswith('reviewed_nw_')), 6)
        self.assertGreaterEqual(sum(1 for r in stage_reviewed if r['source'].startswith('reviewed_eld_a_')), 6)
        self.assertGreaterEqual(sum(1 for r in stage_reviewed if r['source'].startswith('reviewed_eld_a2_')), 6)

        for item in stage_reviewed:
            pts = [dict(zip(('x', 'y', 'z'), p)) for p in item['path']]
            self.assertTrue(worker.validate_escape_points(pts, item['node'], anchor), msg=item['source'])
            self.assertTrue(worker.in_escape_corridor(pts, bounds, back), msg=item['source'])
            met = worker.escape_geometry_metrics(pts, item['node'], anchor)
            self.assertEqual(met['sharp_turns'], 0, msg=f"{item['source']} sharp_turns={met['sharp_turns']}")
            min_e = min(math.hypot(p[0] - ex, p[1] - ey) for p in item['path'] for ex, ey in elites)
            self.assertGreaterEqual(min_e, 50.0, msg=f"{item['source']} min_elite={min_e}")
            min_s = min(math.hypot(p[0] - sx, p[1] - sy) for p in item['path'] for sx, sy in sirens)
            self.assertGreaterEqual(min_s, 150.0, msg=f"{item['source']} min_siren={min_s}")

        def line_pts(a, b, step=1.5):
            d = math.dist(a, b)
            n = max(1, int(math.ceil(d / step)))
            return [[a[j] + (b[j] - a[j]) * i / n for j in range(3)] for i in range(n + 1)]

        class FakeCorridorNav:
            persistent = True
            def reset(self):
                pass
            def ground_escape(self, x, y, z, *, timeout=0.12):
                return None
            def query_escape(self, a, b, *, timeout=0.25):
                samples = line_pts(a, b)
                if not worker.in_escape_corridor(samples, bounds, back):
                    raise RuntimeError('nav path unavailable: surface walk left planned corridor')
                return {'status': 'PASS', 'surface_samples': samples}
            def __call__(self, a, b):
                return self.query_escape(a, b)

        st = {
            'self': {'guid': '9', 'level': 44, 'health': 2100, 'max_health': 2439, 'ghost': False, 'in_combat': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [],
            'event_log': [],
        }
        bk = types.SimpleNamespace(_nav=FakeCorridorNav(), _densify=session.PureNetworkBackend._densify)

        # Verify straightening from deep north_meadow, deep north_woods, deep core, and east slope A / A2
        cases = [
            ([3679.81, -4089.08, 107.834], [3630.69, -4119.08, 102.24]),   # north_meadow
            ([3719.89, -4577.79, 130.47], [3759.65, -4442.64, 144.103]),   # north_woods
            ([3378.06, -4421.35, 102.402], [3446.03, -4444.12, 135.66]),   # core
            ([3493.64, -4649.79, 103.047], [3443.97, -4614.21, 104.38]),   # eldarath_west_upper (A)
            ([3478.82, -4848.55, 129.19], [3502.96, -4811.58, 122.98]),    # eldarath_west_lower (A2)
        ]
        for origin, detour_pt in cases:
            bad_raw = (
                line_pts(origin, detour_pt)
                + line_pts(detour_pt, origin)[1:]
                + line_pts(origin, detour_pt)[1:]
                + line_pts(detour_pt, spec['base']['goal'])[1:]
                + back[1:]
            )
            bad_esc = {
                'origin': list(origin),
                'points': [dict(zip(('x', 'y', 'z'), p)) for p in bad_raw],
                'safe_anchor': list(anchor),
                'source': 'bad_azshara_loop',
            }
            rebound, info = worker.straighten_escape(
                escape=bad_esc,
                actual=origin,
                anchor=anchor,
                bounds=bounds,
                route_back=back,
                reviewed_returns=reviewed,
                state=st,
                hostile=set(),
                self_guid='9',
                now=1000,
                backend=bk,
                emergency=True,
                use_emergency_nav=True,
                max_targets=8,
                wall_budget=0.40,
                query_timeout=0.22,
            )
            self.assertIsNotNone(info)
            self.assertEqual(info['after_sharp_turns'], 0)
            self.assertTrue(worker.validate_escape_points(rebound['points'], origin, anchor))
            self.assertTrue(worker.in_escape_corridor(rebound['points'], bounds, back))
            min_e = min(math.hypot(p['x'] - ex, p['y'] - ey) for p in rebound['points'] for ex, ey in elites)
            self.assertGreaterEqual(min_e, 50.0)

    def test_patrol_block_ttl_and_azshara_no_pingpong(self):
        from agent_wow_spawn_patrol import SpawnPatrolMemory
        stage_path = ROOT / 'data/stages/44_48_azshara_valormok.json'
        spawns_path = ROOT / 'data/stages/44_48_azshara_valormok_spawns.json'
        spec = json.loads(stage_path.read_text(encoding='utf-8'))
        self.assertEqual(spec['max_target_level_delta'], 4)
        self.assertEqual(spec['max_defend_level_delta'], 4)
        self.assertEqual(spec['multi_attacker_max_level_delta'], 3)
        self.assertGreaterEqual(float(spec.get('visit_cooldown_seconds', 0.0)), 60.0)

        # High-danger (+4 lv48 at lv44 or elite) preflight blockers get long 120s TTL; fightable keeps 15s
        lv48_blk = [{'entry': 8762, 'level': 48, 'rank': 0, 'fightable': False, 'high_danger': True}]
        lv47_blk = [{'entry': 6375, 'level': 47, 'rank': 0, 'fightable': True, 'high_danger': False}]
        self.assertEqual(worker.patrol_block_ttl(lv48_blk, 44, max_defend_delta=3), 120.0)
        self.assertEqual(worker.patrol_block_ttl(lv47_blk, 44, max_defend_delta=3), 15.0)
        self.assertEqual(worker.patrol_block_ttl([], 44, max_defend_delta=3), 15.0)

        # Regression from s1: when spots 16..19 are blocked by lv48 (120s TTL) and spot 12 is on kill CD,
        # walking 26s from spot 15 back to spot 10 must NOT ping-pong back to spot 15!
        bounds = [spec['bounds']] + [r for z in spec['bounds_expansion']['zones'] for r in z['rects']]
        mem = SpawnPatrolMemory.from_dict(json.loads(spawns_path.read_text(encoding='utf-8')))
        mem.visit_cooldown_seconds = float(spec['visit_cooldown_seconds'])
        mem.set_active_rects(bounds[1:])
        by_id = {s['id']: s for s in mem.spots}
        by_id[12]['last_killed_at'] = 100.0
        mem.mark_nearby_visited(by_id[15]['nav_pos'], now=200.0)
        for sid in (16, 17, 18, 19):
            mem.mark_blocked(f'spot:{sid}', now=205.0, ttl=120.0)
        # Arriving at spot 10 26s later (t=231): spot 15 is still on 75s visit cooldown, 16..19 blocked -> advances tour!
        dest = mem.next_destination(by_id[10]['nav_pos'], now=231.0)
        self.assertIsNotNone(dest)
        self.assertNotIn(dest['spot_id'], (10, 15, 16, 17, 18, 19))

    def test_unsafe_hold_micro_resume_does_not_consume_session_resume_budget(self):
        old_p = dict(worker.P)
        try:
            worker.P.update({'start_level': 40, 'stop_level': 44})
            self.assertTrue(worker.is_unsafe_hold_micro_resume(
                'unsafe hold',
                {'mode': 'field_leash', 'status': 'resumed_in_field', 'fallback_to_anchor': False},
            ))
            self.assertFalse(worker.is_unsafe_hold_micro_resume(
                'unsafe hold',
                {'mode': 'field_leash', 'status': 'resumed', 'fallback_to_anchor': True},
            ))
            self.assertFalse(worker.is_unsafe_hold_micro_resume(
                'incoming encounter not eligible for continued combat',
                {'mode': 'field_leash', 'status': 'resumed_in_field', 'fallback_to_anchor': False},
            ))

            base_kw = dict(
                enabled=True,
                field_stop='unsafe hold',
                stop_requested_reason=None,
                kills=78,
                max_kills=260,
                last_resume_kills=78,
                resumes_done=8,
                max_resumes=8,
                remaining_seconds=1800.0,
                min_remaining_seconds=180.0,
                self_state={'level': 40, 'health': 2219, 'ghost': False},
                has_valid_escape=True,
                has_corridor=True,
                allow_zero_kill_first_resume=True,
                exempt_unsafe_hold=True,
                unsafe_hold_resumes=5,
                unsafe_hold_since_kill=0,
            )
            # Even when resumes_done == max_resumes (8/8) and kills == last_resume_kills,
            # an exempt 'unsafe hold' micro-step is still permitted.
            self.assertEqual(worker.can_resume_in_session(**base_kw), (True, 'eligible'))
            # Runaway safety fuse: too many consecutive unsafe holds without a kill still stops.
            self.assertEqual(
                worker.can_resume_in_session(**{**base_kw, 'unsafe_hold_since_kill': 3}),
                (False, 'too_many_unsafe_holds_without_kill'),
            )
            # Runaway safety fuse: total unsafe holds cap still stops.
            self.assertEqual(
                worker.can_resume_in_session(**{**base_kw, 'unsafe_hold_resumes': 40}),
                (False, 'max_unsafe_hold_resumes_reached'),
            )
            # Real combat retreat stops still strictly respect max_resumes=8.
            self.assertEqual(
                worker.can_resume_in_session(**{**base_kw, 'field_stop': 'combat_recovery_retreat', 'kills': 79}),
                (False, 'max_resumes_reached'),
            )
        finally:
            worker.P.clear()
            worker.P.update(old_p)

    def test_observed_nav_timeout_force_kills_without_quit_wait(self):
        class FakeProc:
            def __init__(self):
                self.writes = []
                self.stdin = types.SimpleNamespace(write=self.writes.append, flush=lambda: None, close=lambda: None)
                self.stdout = types.SimpleNamespace(readline=lambda: '', close=lambda: None)
                self.stderr = types.SimpleNamespace(close=lambda: None)
                self.killed = False
                self.wait_timeouts = []
            def poll(self):
                return 0 if self.killed else None
            def kill(self):
                self.killed = True
            def wait(self, timeout=None):
                self.wait_timeouts.append(timeout)
                return 0

        bk = types.SimpleNamespace(drain=lambda: {'self': {'health': 1000, 'ghost': False}, 'transport_poll': {'caught_up': True}, 'errors': []}, cursor=1)
        nav = obs_nav.ObservedNav(bk, '/bin/true', '/tmp', lambda r: None, persistent=True)
        fp = FakeProc()
        nav._proc = fp
        old_select = obs_nav.select.select
        try:
            obs_nav.select.select = lambda r, w, x, t: ([], [], [])
            with self.assertRaises(obs_nav.subprocess.TimeoutExpired):
                nav._query_persistent('GROUND 0 0 0', 0.05)
            self.assertTrue(fp.killed)
            self.assertNotIn('QUIT\n', fp.writes)
            self.assertNotIn(1.0, fp.wait_timeouts)
        finally:
            obs_nav.select.select = old_select

    def test_atomic_write_json_retries_transient_permission_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / 'trial_report.json'
            sleeps = []
            calls = {'n': 0}
            orig_replace = Path.replace

            def flaky_replace(self_path, dst):
                calls['n'] += 1
                if calls['n'] <= 3:
                    raise PermissionError('simulated DrvFs lock')
                return orig_replace(self_path, dst)

            with unittest.mock.patch.object(Path, 'replace', flaky_replace):
                worker.atomic_write_json(target, {'ok': True, 'kills': 7}, max_retries=5, retry_delay=0.05, sleep_fn=sleeps.append)
            self.assertEqual(calls['n'], 4)
            self.assertEqual(sleeps, [0.05, 0.05, 0.05])
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'ok': True, 'kills': 7})

            # Exhausting max_retries re-raises PermissionError after max_retries sleeps
            sleeps2 = []
            with unittest.mock.patch.object(Path, 'replace', side_effect=PermissionError('persistent lock')):
                with self.assertRaises(PermissionError):
                    worker.atomic_write_json(target, {'ok': False}, max_retries=5, retry_delay=0.05, sleep_fn=sleeps2.append)
            self.assertEqual(sleeps2, [0.05, 0.05, 0.05, 0.05, 0.05])

    def test_confirm_anchor_safe65_waits_for_ora_poison_11918_then_enforces_full_65s(self):
        # Exact captured AzerothCore 3.3.5a payloads from ora_razorhill_5_10_20261226_s1
        # seq 5695: SMSG_AURA_UPDATE (0x496) slot 2 spell 11918 flags=0xA1 dur=14895ms on guid 14
        poison_apply_b64 = 'AQ4Cji4AAKEGANsVJjUMMPGYOgAALzoAAA=='
        # seq 5864: SMSG_PERIODICAURALOG (0x24e) tgt=14 spell=11918 aura_type=3 dmg=1
        poison_tick_b64 = 'AQ7bFSY1DDDxji4AAAEAAAADAAAAAQAAAAAAAAAIAAAAAAAAAAAAAAAA'
        # seq 5865: SMSG_AURA_UPDATE (0x496) slot 2 spell=0 (expired)
        poison_clear_b64 = 'AQ4CAAAAAA=='

        import base64
        decoded_tick = worker.decode_periodic_damage_log(base64.b64decode(poison_tick_b64))
        self.assertIsNotNone(decoded_tick)
        self.assertEqual(decoded_tick['target'], '14')
        self.assertEqual(decoded_tick['spell'], 11918)
        self.assertEqual(decoded_tick['aura_type'], 3)
        self.assertEqual(decoded_tick['damage'], 1)

        now = [1000.0]
        event_log = [
            {'sequence': 5695, 'kind': 'spell_control_raw', 'opcode': 0x496, 'payload_base64': poison_apply_b64},
            {'sequence': 5838, 'kind': 'spell_damage_raw', 'opcode': 0x24e, 'payload_base64': poison_tick_b64},
        ]
        hp_state = [146]

        def fake_clock():
            return now[0]

        def fake_sleep(dt):
            now[0] += dt
            # At t=1004.0 (4s later), final Poison tick drops HP 146->145 and expires aura
            if abs(now[0] - 1004.0) < 1e-6:
                event_log.append({'sequence': 5864, 'kind': 'spell_damage_raw', 'opcode': 0x24e, 'payload_base64': poison_tick_b64})
                event_log.append({'sequence': 5865, 'kind': 'spell_control_raw', 'opcode': 0x496, 'payload_base64': poison_clear_b64})
                hp_state[0] = 145
            # At t=1006.0, out-of-combat regen restores 145->146
            elif abs(now[0] - 1006.0) < 1e-6:
                hp_state[0] = 146

        def fake_drain():
            return {
                'self': {'level': 5, 'health': hp_state[0], 'max_health': 146, 'ghost': False, 'in_combat': False},
                'event_log': list(event_log),
                'visible_objects': [],
                'errors': [],
            }

        settle_events = []
        final_st = worker.confirm_anchor_safe65(
            fake_drain,
            self_guid='14',
            level_check=lambda lv: 5 <= lv <= 10,
            duration_seconds=65.0,
            poll_interval=2.0,
            settle_budget_seconds=90.0,
            clock=fake_clock,
            sleep=fake_sleep,
            events_out=settle_events,
        )
        self.assertEqual(final_st['self']['health'], 146)
        # Must wait through t=1006.0 (poison expired + full HP restored), then run a FULL 65.0s unbroken window!
        self.assertGreaterEqual(now[0], 1006.0 + 65.0)
        self.assertTrue(any(e['event'] == 'safe65_pre_settle_wait' for e in settle_events))
        self.assertTrue(any(e['event'] == 'safe65_window_started' for e in settle_events))

    def test_confirm_anchor_safe65_restarts_full_window_on_mid_window_dot_and_rejects_unexplained_or_combat(self):
        poison_tick_b64 = 'AQ7bFSY1DDDxji4AAAEAAAADAAAAAQAAAAAAAAAIAAAAAAAAAAAAAAAA'

        # Case 1: Mid-window periodic damage tick (0x24e) out of combat restarts the 65s proof from 0
        now = [2000.0]
        event_log = []
        hp_state = [146]

        def sleep_dot(dt):
            now[0] += dt
            if abs(now[0] - 2004.0) < 1e-6:
                event_log.append({'sequence': 10, 'kind': 'spell_damage_raw', 'opcode': 0x24e, 'payload_base64': poison_tick_b64})
                hp_state[0] = 145
            elif abs(now[0] - 2006.0) < 1e-6:
                hp_state[0] = 146

        events = []
        worker.confirm_anchor_safe65(
            lambda: {
                'self': {'level': 5, 'health': hp_state[0], 'max_health': 146, 'ghost': False, 'in_combat': False},
                'event_log': list(event_log),
                'visible_objects': [],
                'errors': [],
            },
            self_guid='14',
            level_check=lambda lv: 5 <= lv <= 10,
            duration_seconds=65.0,
            poll_interval=2.0,
            settle_budget_seconds=90.0,
            clock=lambda: now[0],
            sleep=sleep_dot,
            events_out=events,
        )
        self.assertGreaterEqual(now[0], 2006.0 + 65.0)
        self.assertTrue(any(e['event'] == 'safe65_dot_restart' for e in events))

        # Case 2: Unexplained HP drop (no active debuff, no new 0x24e) MUST fail immediately
        t2 = [3000.0]
        hp2 = [146]

        def sleep_unexplained(dt):
            t2[0] += dt
            if abs(t2[0] - 3004.0) < 1e-6:
                hp2[0] = 145

        with self.assertRaises(RuntimeError) as ctx:
            worker.confirm_anchor_safe65(
                lambda: {
                    'self': {'level': 5, 'health': hp2[0], 'max_health': 146, 'ghost': False, 'in_combat': False},
                    'event_log': [],
                    'visible_objects': [],
                    'errors': [],
                },
                self_guid='14',
                level_check=lambda lv: 5 <= lv <= 10,
                duration_seconds=65.0,
                poll_interval=2.0,
                settle_budget_seconds=90.0,
                clock=lambda: t2[0],
                sleep=sleep_unexplained,
            )
        self.assertIn('safe65_hp_drop', str(ctx.exception))

        # Case 3: Combat during safe65 MUST fail immediately even with active DoT
        poison_apply_b64 = 'AQ4Cji4AAKEGANsVJjUMMPGYOgAALzoAAA=='
        with self.assertRaises(RuntimeError) as ctx_combat:
            worker.confirm_anchor_safe65(
                lambda: {
                    'self': {'level': 5, 'health': 146, 'max_health': 146, 'ghost': False, 'in_combat': True},
                    'event_log': [{'sequence': 1, 'kind': 'spell_control_raw', 'opcode': 0x496, 'payload_base64': poison_apply_b64}],
                    'visible_objects': [],
                    'errors': [],
                },
                self_guid='14',
                level_check=lambda lv: 5 <= lv <= 10,
                duration_seconds=65.0,
                poll_interval=2.0,
                settle_budget_seconds=90.0,
                clock=lambda: 4000.0,
                sleep=lambda dt: None,
            )
        self.assertIn('safe65_unsafe', str(ctx_combat.exception))

        # Case 4: Long non-damage negative debuff (e.g. 600s) must NOT falsely block safe65
        import base64, struct
        # Build SMSG_AURA_UPDATE for guid=14 (packed 0x01, 0x0e), slot=5, spell=15007 (Res Sickness),
        # flags=0xA8 (AFLAG_NEGATIVE|AFLAG_DURATION|AFLAG_CASTER), level=5, stacks=0, max_dur=600000, dur=600000
        long_debuff_raw = bytes([0x01, 0x0e]) + struct.pack('<BIBBBII', 5, 15007, 0xA8, 5, 0, 600000, 600000)
        long_debuff_b64 = base64.b64encode(long_debuff_raw).decode()
        t4 = [5000.0]
        worker.confirm_anchor_safe65(
            lambda: {
                'self': {'level': 5, 'health': 146, 'max_health': 146, 'ghost': False, 'in_combat': False},
                'event_log': [{'sequence': 1, 'kind': 'spell_control_raw', 'opcode': 0x496, 'payload_base64': long_debuff_b64}],
                'visible_objects': [],
                'errors': [],
            },
            self_guid='14',
            level_check=lambda lv: 5 <= lv <= 10,
            duration_seconds=65.0,
            poll_interval=2.0,
            settle_budget_seconds=90.0,
            clock=lambda: t4[0],
            sleep=lambda dt: t4.__setitem__(0, t4[0] + dt),
        )
        # Started immediately at t=5000 without blocking on 600s non-damage debuff
        self.assertLess(t4[0], 5000.0 + 70.0)

        # Case 5: Persistent DoT exceeding settle_budget_seconds raises timeout
        t5 = [6000.0]
        with self.assertRaises(RuntimeError) as ctx_to:
            worker.confirm_anchor_safe65(
                lambda: {
                    'self': {'level': 5, 'health': 146, 'max_health': 146, 'ghost': False, 'in_combat': False},
                    'event_log': [{'sequence': 1, 'kind': 'spell_control_raw', 'opcode': 0x496, 'payload_base64': poison_apply_b64}],
                    'visible_objects': [],
                    'errors': [],
                },
                self_guid='14',
                level_check=lambda lv: 5 <= lv <= 10,
                duration_seconds=65.0,
                poll_interval=2.0,
                settle_budget_seconds=10.0,
                clock=lambda: t5[0],
                sleep=lambda dt: t5.__setitem__(0, t5[0] + dt),
            )
        self.assertIn('safe65_dot_settle_timeout', str(ctx_to.exception))

    def test_vertical_return_seam_from_reversed_fall_is_repaired_by_straighten_escape_and_field_leash(self):
        """Reproduce ora_ashenvale_lv27_30_20261228_r1_s3 Move 59 reversed fall seam (dxy=0, dz=0.6275yd)."""
        # 1) Verify the Ashenvale stage's own base.back has zero vertical return seams.
        ash_stage = json.loads((ROOT / 'data/stages/27_30_ashenvale_splintertree_5yd.json').read_text(encoding='utf-8'))
        ash_back = ash_stage['base']['back']
        self.assertTrue(
            worker.validate_escape_points(
                [dict(zip(('x', 'y', 'z'), p)) for p in ash_back],
                ash_back[0],
                ash_stage['base']['login_anchor'],
            )
        )

        # 2) Build a straight, non-crooked escape route that contains the exact reversed
        #    Move 59 vertical-only ledge landing seam (dxy=0.0, dz=+0.627548 > MAX_VERTICAL_SEAM=0.55).
        start = [2097.658, -2076.1978, 109.57989]
        seam_lo = [2083.87197, -2089.49577, 118.261949]
        seam_hi = [2083.87197, -2089.49577, 118.889497]
        goal = [2071.3999, -2290.6001, 107.4682]
        anchor = [2071.3999, -2330.6001, 102.42808]
        bounds = [1940.0, 2235.0, -2365.0, -1940.0]

        def line_pts(a, b, step=3.0):
            d = math.dist(a, b)
            n = max(1, int(math.ceil(d / step)))
            return [[a[j] + (b[j] - a[j]) * i / n for j in range(3)] for i in range(n + 1)]

        route_back = line_pts(goal, anchor)
        broken_raw = (
            line_pts(start, seam_lo)
            + [seam_hi]
            + line_pts(seam_hi, goal)[1:]
            + route_back[1:]
        )
        broken_escape = {
            'origin': list(start),
            'points': [dict(zip(('x', 'y', 'z'), p)) for p in broken_raw],
            'safe_anchor': list(anchor),
            'source': 'accepted movement prefix reversed onto prepared escape',
        }
        # Confirm it fails return_chunks with the exact ValueError before repair.
        self.assertFalse(worker.validate_escape_points(broken_escape['points'], start, anchor))
        with self.assertRaisesRegex(ValueError, 'unsupported vertical return seam'):
            worker.return_chunks(broken_escape['points'], start, anchor, max_segment=12, max_total=30)

        class FakeRepairNav:
            persistent = True
            def reset(self):
                pass
            def query_escape(self, a, b, *, timeout=0.25):
                # Reproduce exact Ashenvale hillside MMAP voxel Z offset at [2097.66, -2076.2, 109.58]
                # (dxy=0.0001 yd, dz=+1.3978 yd > 1.0 yd) to verify _densify_nav_connector accepts it
                # without creating a synthetic vertical-only seam at path[0]->path[1].
                samples = line_pts(a, b)
                samples[0] = [a[0] - 0.00009, a[1] + 0.00005, a[2] + 1.39781]
                return {'status': 'PASS', 'surface_samples': samples}
            def __call__(self, a, b):
                return self.query_escape(a, b)

        st_idle = {
            'self': {'guid': '14', 'level': 27, 'health': 1009, 'max_health': 1009, 'ghost': False, 'in_combat': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [],
            'event_log': [],
        }
        bk = types.SimpleNamespace(_nav=FakeRepairNav(), _densify=session.PureNetworkBackend._densify)
        # Even out-of-combat and without a 15yd length reduction, straighten_escape MUST repair an invalid escape.
        rebound, info = worker.straighten_escape(
            escape=broken_escape,
            actual=start,
            anchor=anchor,
            bounds=bounds,
            route_back=route_back,
            reviewed_returns=[{'node': goal, 'path': route_back, 'source': 'reviewed_goal_return'}],
            state=st_idle,
            hostile=set(),
            self_guid='14',
            now=1000,
            backend=bk,
            emergency=False,
        )
        self.assertIsNotNone(info)
        self.assertTrue(info['repaired_invalid_escape'])
        self.assertEqual(info['mode'], 'repair')
        self.assertTrue(info['source'].startswith('repair_'))
        self.assertTrue(worker.validate_escape_points(rebound['points'], start, anchor))
        chunks = worker.return_chunks(rebound['points'], start, anchor, max_segment=12, max_total=30)
        self.assertGreaterEqual(len(chunks), 1)
        self.assertLessEqual(math.dist(worker.xyz(chunks[-1][-1]), anchor), 0.1)

        # 3) execute_field_leash_retreat_and_resume invokes repair_escape_fn when escape has a vertical seam.
        orig_cfg = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig_cfg)
        worker.configure('fixture_ashenvale_seam', ROOT / 'data/stages/27_30_ashenvale_splintertree_5yd.json', char_guid='14')
        pos_box = {'pos': list(start)}
        esc_box = {'esc': broken_escape}
        repaired_calls = []
        t_now = [0.0]

        def _repair_cb(st_arg, here_arg):
            repaired_calls.append(list(here_arg))
            r_esc, r_info = worker.straighten_escape(
                escape=esc_box['esc'],
                actual=here_arg,
                anchor=anchor,
                bounds=bounds,
                route_back=route_back,
                reviewed_returns=[{'node': goal, 'path': route_back, 'source': 'reviewed_goal_return'}],
                state=st_arg,
                hostile=set(),
                self_guid='14',
                now=1000,
                backend=bk,
                emergency=False,
            )
            if r_info:
                esc_box['esc'] = r_esc

        def _fake_rpc(method, params):
            if method == 'bridge.follow_path':
                end_pt = params['points'][-1]
                return {'result': {'submittedPosition': [end_pt['x'], end_pt['y'], end_pt['z'], 0.0]}}
            return {'result': {'ok': True}}

        resumed, rec = worker.execute_field_leash_retreat_and_resume(
            reason='bounded patrol without a confirmed kill',
            kills_so_far=12,
            anchor=anchor,
            self_guid='14',
            hostile=set(),
            deadline=1000.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos_box['pos'],
            set_pos=lambda p: pos_box.__setitem__('pos', list(p[:3])),
            get_escape=lambda: esc_box['esc'],
            set_escape=lambda e: esc_box.__setitem__('esc', e),
            drain_fn=lambda: st_idle,
            rpc_fn=_fake_rpc,
            stream_now_fn=lambda: 1000,
            wait_recovery_fn=lambda *_a, **_kw: ('ready', {}),
            return_to_bounds_fn=lambda: True,
            inside_fn=lambda _p: True,
            repair_escape_fn=_repair_cb,
            clock=lambda: t_now[0],
            wall_clock=lambda: t_now[0],
            sleep=lambda s: t_now.__setitem__(0, t_now[0] + float(s)),
        )
        self.assertTrue(resumed)
        self.assertEqual(len(repaired_calls), 1)
        self.assertGreaterEqual(rec['chunks_retreated'], 1)

    def test_retreat_slide_detour_never_stitches_underground_chord_and_replans(self):
        """Reproduce ora_ashenvale_lv27_30_20261228_r2_s8 slide-back detour in retreat().

        When a chunk slides downhill back to [2116.69, -2210.19, 144.14] (25.3 yd from
        chunk[-1]), retreat must NEVER stitch an unverified chord `[actual] + suffix`
        straight through terrain; it must rejoin verified suffix if landed forward on it,
        or replan via Detour, or fail closed.
        """
        origin = [2116.769, -2210.1458, 144.23448]
        slid_actual = [2116.6885, -2210.194, 144.13623]
        chunk_end = [2094.9519, -2223.03174, 141.37291]
        mid_suffix = [2085.0, -2231.0, 134.0]
        anchor = [2075.0, -2240.0, 128.0]

        def line_pts(a, b, step=3.0):
            d = math.dist(a, b)
            n = max(1, int(math.ceil(d / step)))
            return [dict(zip(('x', 'y', 'z'), [a[j] + (b[j] - a[j]) * i / n for j in range(3)])) for i in range(n + 1)]

        ch0 = line_pts(origin, chunk_end)
        ch1 = line_pts(chunk_end, mid_suffix)
        ch2 = line_pts(mid_suffix, anchor)
        chunks = [ch0, ch1, ch2]
        escape = {
            'origin': list(origin),
            'points': ch0 + ch1[1:] + ch2[1:],
            'safe_anchor': list(anchor),
            'source': 'existing',
        }

        # 1) Without replan_fn, a 25.3 yd slide-back MUST fail closed instead of stitching an underground chord.
        with self.assertRaisesRegex(RuntimeError, 'retreat fall/slide detour'):
            worker.reconcile_retreat_escape_after_chunk(escape, chunks, slid_actual, replan_fn=None)

        # 2) If a forward downhill fall lands within <= 2.5 yd of a verified suffix point, trim cleanly onto suffix.
        forward_land = [ch1[2]['x'] + 0.3, ch1[2]['y'] - 0.2, ch1[2]['z'] - 0.1]
        esc_fwd, tail_fwd, info_fwd = worker.reconcile_retreat_escape_after_chunk(
            escape, chunks, forward_land, replan_fn=None
        )
        self.assertIsNotNone(info_fwd)
        self.assertEqual(info_fwd['mode'], 'detour_suffix_rejoin')
        self.assertTrue(worker.validate_escape_points(esc_fwd['points'], forward_land, anchor))
        self.assertGreater(len(tail_fwd), 0)

        # 3) With replan_fn, a 25.3 yd slide-back triggers Detour replanning from slid_actual.
        replan_calls = []
        clean_route = line_pts(slid_actual, anchor)

        def _replan(cur_act):
            replan_calls.append(list(cur_act))
            rebound = {
                'origin': list(cur_act),
                'points': clean_route,
                'safe_anchor': list(anchor),
                'source': 'repair_reviewed_patrol_node_return',
            }
            return rebound, {'mode': 'repair', 'source': rebound['source']}

        esc_rep, tail_rep, info_rep = worker.reconcile_retreat_escape_after_chunk(
            escape, chunks, slid_actual, replan_fn=_replan
        )
        self.assertEqual(len(replan_calls), 1)
        self.assertEqual(replan_calls[0], slid_actual)
        self.assertEqual(esc_rep['source'], 'repair_reviewed_patrol_node_return')
        self.assertGreater(info_rep['detour_endpoint_gap'], 20.0)
        self.assertTrue(worker.validate_escape_points(esc_rep['points'], slid_actual, anchor))
        self.assertEqual(len(tail_rep), len(clean_route) - 1)

    def test_straighten_escape_xy_coincident_voxel_z_and_surface_prefix_filter(self):
        """Reproduce Ashenvale 49-deg slope voxel Z=+2.14yd offset and cliff-slide candidate rejection."""
        act = [2116.6885, -2210.194, 144.13623]
        voxel_start = [2116.68848, -2210.19409, 146.27528]  # dxy=0.0001 yd, dz=+2.139 yd
        west_cliff_node = [2071.4, -2290.6, 107.5]
        east_downhill_node = [2161.3, -2248.6, 106.8]
        anchor = [2338.0, -2540.0, 102.42808]
        bounds = [1940.0, 2235.0, -2365.0, -1940.0]

        def line_pts(a, b, step=4.0):
            d = math.dist(a, b)
            n = max(1, int(math.ceil(d / step)))
            return [[a[j] + (b[j] - a[j]) * i / n for j in range(3)] for i in range(n + 1)]

        west_tail = line_pts(west_cliff_node, anchor)
        east_tail = line_pts(east_downhill_node, anchor)
        broken_escape = {
            'origin': list(act),
            'points': [dict(zip(('x', 'y', 'z'), p)) for p in line_pts(act, west_cliff_node) + west_tail[1:]],
            'safe_anchor': list(anchor),
            'source': 'existing',
        }

        class FakeAshenvaleNav:
            persistent = True
            def __init__(self, ground_point):
                self.ground_point = ground_point
                self.queries = []
            def reset(self):
                pass
            def ground_escape(self, x, y, z, *, timeout=0.15):
                return list(self.ground_point)
            def query_escape(self, a, b, *, timeout=0.25):
                self.queries.append((list(a), list(b)))
                if abs(a[2] - act[2]) < 0.5:
                    raise RuntimeError('nav path unavailable: experimental endpoint projection exceeds 1 yard; arrival not authorized')
                samples = line_pts(a, b)
                samples[0] = list(self.ground_point)
                return {'status': 'PASS', 'surface_samples': samples}

        class FakeSurfaceSolver:
            """Simulates west cliff sliding back to start, east downhill walking cleanly."""
            def solve_path(self, origin, pts, **_kw):
                first_dx = pts[-1]['x'] - origin[0]
                if first_dx < 0:
                    # Going West up 55-deg cliff slides right back to origin!
                    return types.SimpleNamespace(
                        points=[{'x': origin[0], 'y': origin[1], 'z': origin[2]}],
                        summary={'fall_events': 1},
                    )
                return types.SimpleNamespace(
                    points=list(pts),
                    summary={'fall_events': 0},
                )

        st_idle = {
            'self': {'guid': '14', 'level': 27, 'health': 1009, 'max_health': 1009, 'ghost': False, 'in_combat': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [],
            'event_log': [],
        }
        reviewed = [
            {'node': west_cliff_node, 'path': west_tail, 'source': 'west_cliff_return'},
            {'node': east_downhill_node, 'path': east_tail, 'source': 'east_downhill_return'},
        ]

        # 1) Strictly XY-coincident voxel start succeeds, rejects west cliff via surface solver, picks east downhill.
        nav_ok = FakeAshenvaleNav(voxel_start)
        bk_ok = types.SimpleNamespace(
            _nav=nav_ok,
            _densify=session.PureNetworkBackend._densify,
            surface_solver=FakeSurfaceSolver(),
            allow_swim=False,
        )
        rebound, info = worker.straighten_escape(
            escape=broken_escape,
            actual=act,
            anchor=anchor,
            bounds=bounds,
            route_back=west_tail,
            reviewed_returns=reviewed,
            state=st_idle,
            hostile=set(),
            self_guid='14',
            now=1000,
            backend=bk_ok,
            emergency=False,
            use_emergency_nav=True,
            max_targets=8,
            wall_budget=2.5,
            query_timeout=0.5,
            force_repair=True,
        )
        self.assertIsNotNone(info)
        self.assertEqual(info['source'], 'repair_east_downhill_return')
        # Emitted path must start at real ground-snapped `act`, never floating voxel Z!
        self.assertLessEqual(math.dist(worker.xyz(rebound['points'][0]), act), 1e-6)
        self.assertTrue(worker.validate_escape_points(rebound['points'], act, anchor))

        # 2) Far off-mesh ground projection (dxy=1.2 yd > 0.85 yd) must NEVER be accepted as start override.
        nav_shifted = FakeAshenvaleNav([act[0] + 1.2, act[1], voxel_start[2]])
        bk_shifted = types.SimpleNamespace(
            _nav=nav_shifted,
            _densify=session.PureNetworkBackend._densify,
            surface_solver=FakeSurfaceSolver(),
            allow_swim=False,
        )
        _, info_shifted = worker.straighten_escape(
            escape=broken_escape,
            actual=act,
            anchor=anchor,
            bounds=bounds,
            route_back=west_tail,
            reviewed_returns=reviewed,
            state=st_idle,
            hostile=set(),
            self_guid='14',
            now=1000,
            backend=bk_shifted,
            emergency=False,
            use_emergency_nav=True,
            max_targets=8,
            wall_budget=2.5,
            query_timeout=0.5,
            force_repair=True,
        )
        self.assertIsNone(info_shifted)

    def test_main_finally_closes_nav_and_surface_only_after_retreat(self):
        """Ensure b._nav.close() and surface_solver.surface.close() run AFTER retreat/town_service/finish_session."""
        src = (ROOT / 'scripts/agent_wow_rectangle_worker.py').read_text(encoding='utf-8')
        tail_start = src.rfind('if need_retreat:retreat()')
        self.assertGreater(tail_start, 0)
        finish_idx = src.find('finish_session(', tail_start)
        nav_close_idx = src.find('b._nav.close()', tail_start)
        surf_close_idx = src.find('surface_solver.surface.close()', tail_start)
        self.assertGreater(finish_idx, tail_start)
        self.assertGreater(nav_close_idx, finish_idx)
        self.assertGreater(surf_close_idx, finish_idx)

    def test_retreat_prefix_rejects_steep_climb_and_repair_targets_cover_corridor(self):
        """Ensure _retreat_prefix_walkable rejects >50deg uphill climbs and repair mode expands targets."""
        anchor = [2338.0, -2540.0, 102.428]
        origin = [2113.7, -2209.2, 149.8]
        # Build a 400yd route_back so denser repair sampling produces more nodes than normal mode
        back = [[2037.8 + (anchor[0] - 2037.8) * i / 40, -2313.7 + (anchor[1] - -2313.7) * i / 40, 102.4] for i in range(41)]
        norm_targets = worker.escape_shortcut_targets(origin, anchor, back, [], validate_escape_tails=False)
        repair_targets = worker.escape_shortcut_targets(origin, anchor, back, [], validate_escape_tails=True)
        self.assertGreater(len(repair_targets), len(norm_targets))

        # _retreat_prefix_walkable must reject candidates whose opening chunk hits >50deg uphill steep_steps
        class _SteepUphillSolver:
            def solve_path(self, orig, pts, **_kw):
                return types.SimpleNamespace(
                    points=list(pts),
                    steep_steps=[{'index': 1, 'source': 'map', 'step_slope_deg': 54.0, 'surface_slope_deg': 55.0, 'dz': 0.6}],
                )

        cand = [dict(zip(('x', 'y', 'z'), p)) for p in [origin, [2150.0, -2250.0, 130.0], anchor]]
        bk_steep = types.SimpleNamespace(surface_solver=_SteepUphillSolver(), allow_swim=False)
        self.assertFalse(worker._retreat_prefix_walkable(bk_steep, origin, cand, anchor))

        # _endpoint_projection_ok mirrors C++ nav gate: strict XY (<=0.6) allows <=2.5yd Z; >0.6 keeps 1.0yd 3D.
        self.assertTrue(worker._endpoint_projection_ok([0, 0, 100.0], [0.0, 0.0, 102.14]))
        self.assertTrue(worker._endpoint_projection_ok([0, 0, 100.0], [0.55, 0.0, 102.45]))
        self.assertFalse(worker._endpoint_projection_ok([0, 0, 100.0], [0.0, 0.0, 102.60]))
        self.assertFalse(worker._endpoint_projection_ok([0, 0, 100.0], [0.7, 0.0, 100.8]))
        self.assertFalse(worker._endpoint_projection_ok([0, 0, 100.0], [1.05, 0.0, 100.0]))

    def test_ashenvale_r3_s1_steep_voxel_and_r3_s2_retreat_replan_offline(self):
        """100% offline reproduction on real Ashenvale nav/maps/vmaps for r3_s1 & r3_s2 field coordinates."""
        import os
        import agent_wow_observed_nav as obs_nav
        from agent_wow_surface import MotionSolver, SurfaceProvider

        nav_bin = ROOT / '.cache/region_nav_resident'
        data_root = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data')
        mmaps = data_root / 'mmaps'
        maps_dir = data_root / 'maps'
        vmaps_dir = data_root / 'vmaps'
        vmap_bin = ROOT / '.cache/vmap_query'
        plan_path = ROOT / 'data/stages/27_30_ashenvale_splintertree_5yd.json'
        if not (nav_bin.is_file() and mmaps.is_dir() and maps_dir.is_dir() and vmaps_dir.is_dir() and vmap_bin.is_file() and plan_path.is_file()):
            self.skipTest('real Ashenvale nav/maps/vmaps assets not present')

        spec = json.loads(plan_path.read_text(encoding='utf-8'))
        anchor = list((spec.get('base') or {}).get('back')[-1][:3])
        route_back = list((spec.get('base') or {}).get('back') or [])
        reviewed = worker.build_reviewed_node_returns(spec)
        bounds = spec.get('bounds')

        old_ab = os.environ.get('AGENT_WOW_NAV_CORRIDOR_AB')
        os.environ['AGENT_WOW_NAV_CORRIDOR_AB'] = '1'
        sp = SurfaceProvider(map_id=1, maps_dir=maps_dir, vmaps_dir=vmaps_dir)
        solver = MotionSolver(sp)
        st_idle = {
            'self': {'guid': '14', 'level': 27, 'health': 1009, 'max_health': 1009, 'ghost': False, 'in_combat': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [],
            'event_log': [],
        }

        class _RealOfflineBackend:
            allow_swim = False
            run_speed = 7.0
            def __init__(self):
                self.cursor = 0
                self.surface_solver = solver
                self._densify = session.PureNetworkBackend._densify
                self.state = st_idle
                self._nav = None
            def drain(self):
                return st_idle
            def stream_now(self):
                return 1000.0

        bk = _RealOfflineBackend()
        nav = obs_nav.ObservedNav(bk, nav_bin, mmaps, lambda *_a, **_kw: None, persistent=True)
        bk._nav = nav
        try:
            self.assertTrue(nav.warm(anchor))
            # 1) r3_s1 steep slope [2025.2241, -2304.5544, 105.098755] (Recast voxel dz=+1.175yd, dxy~=0):
            #    Direct nav query to spot:19 (both forward and reverse) MUST now pass under CORRIDOR_AB=1!
            s1_pos = [2025.2241, -2304.5544, 105.098755]
            spot19 = [1987.47, -2286.07, 95.3688]
            fwd = nav(s1_pos, spot19)
            rev = nav(spot19, s1_pos)
            self.assertEqual(fwd.get('status'), 'PASS')
            self.assertEqual(rev.get('status'), 'PASS')

            # 2) r3_s1 & r3_s2 Ashenvale hillside positions MUST all replan a verified walkable retreat route
            #    via straighten_escape(..., force_repair=True) backed by real MotionSolver.solve_path().
            hillside_cases = [
                ('r3_s1_steep_slope', s1_pos),
                ('r3_s2_move101_hilltop', [2113.7185, -2209.1553, 149.77354]),
                ('r3_s2_move100_ridge', [2118.31, -2210.93, 144.47]),
                ('r3_s2_move99_midslope', [2124.516, -2217.6904, 135.07303]),
            ]
            for label, pos in hillside_cases:
                broken_esc = {
                    'origin': list(pos),
                    'points': [dict(zip(('x', 'y', 'z'), pos)), dict(zip(('x', 'y', 'z'), anchor))],
                    'safe_anchor': list(anchor),
                    'source': 'broken_for_repair',
                }
                rebound, info = worker.straighten_escape(
                    escape=broken_esc,
                    actual=pos,
                    anchor=anchor,
                    bounds=bounds,
                    route_back=route_back,
                    reviewed_returns=reviewed,
                    state=st_idle,
                    hostile=set(),
                    self_guid='14',
                    now=1000.0,
                    backend=bk,
                    emergency=False,
                    use_emergency_nav=True,
                    max_targets=12,
                    wall_budget=4.0,
                    query_timeout=0.8,
                    force_repair=True,
                )
                self.assertIsNotNone(info, f'{label} failed to replan verified route')
                self.assertTrue(worker.validate_escape_points(rebound['points'], pos, anchor), f'{label} invalid escape')
                self.assertTrue(worker._retreat_prefix_walkable(bk, pos, rebound['points'], anchor), f'{label} prefix not walkable')

            # 2b) r4_s5 Ashenvale north_bears slide landing [2128.7405, -1885.7957, 97.61892]:
            #     Direct single-hop Detour paths to southern targets all cut WSW up a 55.3deg hillside;
            #     straighten_escape(..., force_repair=True) MUST escape via a 2-hop NW gentle-slope local bypass
            #     both with expanded north_bears bounds and base bounds, unmounted (7.0) and mounted (11.2).
            r4_s5_pos = [2128.7405, -1885.7957, 97.61892]
            exp_rects = [list(bounds)]
            for z in ((spec.get('bounds_expansion') or {}).get('zones') or ()):
                if isinstance(z.get('bounds'), (list, tuple)) and len(z['bounds']) == 4:
                    exp_rects.append(list(z['bounds']))
                for rect in (z.get('rects') or ()):
                    exp_rects.append(list(rect))
            self.assertGreaterEqual(len(exp_rects), 2)
            for label, bnds, spd in (
                ('r4_s5_north_bears_7yd', exp_rects, 7.0),
                ('r4_s5_north_bears_11yd', exp_rects, 11.2),
                ('r4_s5_base_bounds_7yd', bounds, 7.0),
            ):
                bk.run_speed = spd
                r4_esc = {
                    'origin': list(r4_s5_pos),
                    'points': [dict(zip(('x', 'y', 'z'), r4_s5_pos)), dict(zip(('x', 'y', 'z'), anchor))],
                    'safe_anchor': list(anchor),
                    'source': 'broken_for_r4_s5_repair',
                }
                r4_reb, r4_info = worker.straighten_escape(
                    escape=r4_esc,
                    actual=r4_s5_pos,
                    anchor=anchor,
                    bounds=bnds,
                    route_back=route_back,
                    reviewed_returns=reviewed,
                    state=st_idle,
                    hostile=set(),
                    self_guid='14',
                    now=1000.0,
                    backend=bk,
                    emergency=False,
                    use_emergency_nav=True,
                    max_targets=12,
                    wall_budget=4.0,
                    query_timeout=0.8,
                    force_repair=True,
                )
                self.assertIsNotNone(r4_info, f'{label} failed to replan verified route')
                self.assertIn('local_bypass_', r4_info['source'], f'{label} expected 2-hop local bypass')
                self.assertTrue(worker.validate_escape_points(r4_reb['points'], r4_s5_pos, anchor), f'{label} invalid escape')
                self.assertTrue(worker._retreat_prefix_walkable(bk, r4_s5_pos, r4_reb['points'], anchor), f'{label} prefix not walkable')
            bk.run_speed = 7.0

            # 3) r3_s2 sealed Kalidartree01.m2 hollow interior [2108.325, -2233.583, 123.37723]:
            #    Detour navmesh is a disconnected island; straighten_escape MUST fail closed (never fabricate wall-clip chord).
            trapped = [2108.325, -2233.583, 123.37723]
            trapped_esc = {
                'origin': list(trapped),
                'points': [dict(zip(('x', 'y', 'z'), trapped)), dict(zip(('x', 'y', 'z'), anchor))],
                'safe_anchor': list(anchor),
                'source': 'trapped_hollow',
            }
            _, trapped_info = worker.straighten_escape(
                escape=trapped_esc,
                actual=trapped,
                anchor=anchor,
                bounds=bounds,
                route_back=route_back,
                reviewed_returns=reviewed,
                state=st_idle,
                hostile=set(),
                self_guid='14',
                now=1000.0,
                backend=bk,
                emergency=False,
                use_emergency_nav=True,
                max_targets=12,
                wall_budget=2.5,
                query_timeout=0.5,
                force_repair=True,
            )
            self.assertIsNone(trapped_info)
        finally:
            nav.close()
            if sp.vmap is not None:
                sp.vmap.close()
            if old_ab is None:
                os.environ.pop('AGENT_WOW_NAV_CORRIDOR_AB', None)
            else:
                os.environ['AGENT_WOW_NAV_CORRIDOR_AB'] = old_ab

    def test_straighten_escape_local_gentle_bypass_when_direct_prefixes_climb_steep_slope(self):
        """When all direct targets share a >50deg steep opening prefix, repair mode must try a 2-hop gentle radial bypass."""
        act = [100.0, 100.0, 10.0]
        anchor = [100.0, 0.0, 10.0]
        bounds = [0.0, 200.0, -20.0, 200.0]

        def _line_samples(a, b, step=4.0):
            d = math.dist(a, b)
            n = max(2, int(math.ceil(d / step)))
            return [[a[k] + (b[k] - a[k]) * i / n for k in range(3)] for i in range(n + 1)]

        class _SteepSouthNav:
            persistent = True
            def __init__(self):
                self.direct_calls = 0
                self.bypass_calls = 0
            def ground_escape(self, x, y, z, timeout=0.12):
                return [float(x), float(y), 10.0]
            def query_escape(self, start, end, timeout=0.4):
                # Direct queries from act toward southern targets all cut straight south up a steep ridge
                if math.dist(start, act) < 0.1 and end[1] < 60.0:
                    self.direct_calls += 1
                    ridge = [100.0, 75.0, 20.0]
                    return {'status': 'PASS', 'surface_samples': _line_samples(start, ridge) + _line_samples(ridge, end)[1:]}
                # Local gentle exit heading east/northeast works cleanly; leg 2 from mid to target works cleanly
                self.bypass_calls += 1
                return {'status': 'PASS', 'surface_samples': _line_samples(start, end)}

        class _SteepSouthSolver:
            def solve_path(self, origin, pts, **_kw):
                end = worker.xyz(pts[-1])
                # Steep ridge lies directly south of act (y < origin[1] - 5, |x - 100| < 15)
                if math.dist(origin, act) < 0.5 and end[1] < origin[1] - 5.0 and abs(end[0] - 100.0) < 15.0:
                    return types.SimpleNamespace(
                        points=list(pts),
                        steep_steps=[{'index': 2, 'source': 'map', 'step_slope_deg': 55.3, 'surface_slope_deg': 55.3, 'dz': 0.70}],
                    )
                return types.SimpleNamespace(points=list(pts), steep_steps=[])

        nav = _SteepSouthNav()
        bk = types.SimpleNamespace(
            _nav=nav,
            surface_solver=_SteepSouthSolver(),
            allow_swim=False,
            run_speed=7.0,
            _densify=session.PureNetworkBackend._densify,
        )
        # 6 far southern targets — without early same-direction break + 2-hop bypass, all 6 would fail _retreat_prefix_walkable
        reviewed = [
            {'node': [70.0 + 12.0 * i, 30.0 - 4.0 * i, 10.0], 'path': [[70.0 + 12.0 * i, 30.0 - 4.0 * i, 10.0], anchor], 'source': f'south_ret_{i}'}
            for i in range(6)
        ]
        broken_esc = {
            'origin': list(act),
            'points': [dict(zip(('x', 'y', 'z'), act)), dict(zip(('x', 'y', 'z'), anchor))],
            'safe_anchor': list(anchor),
            'source': 'broken_for_repair',
        }
        rebound, info = worker.straighten_escape(
            escape=broken_esc,
            actual=act,
            anchor=anchor,
            bounds=bounds,
            route_back=[[100.0, 40.0, 10.0], anchor],
            reviewed_returns=reviewed,
            state=None,
            hostile=set(),
            self_guid='14',
            now=1000.0,
            backend=bk,
            emergency=False,
            use_emergency_nav=True,
            max_targets=12,
            wall_budget=2.0,
            query_timeout=0.5,
            force_repair=True,
        )
        self.assertIsNotNone(info)
        self.assertIn('local_bypass_', info['source'])
        self.assertLessEqual(nav.direct_calls, 3, 'should break early after 3 same-direction steep prefix rejections')
        self.assertGreaterEqual(nav.bypass_calls, 2)
        self.assertTrue(worker.validate_escape_points(rebound['points'], act, anchor))
        self.assertTrue(worker._retreat_prefix_walkable(bk, act, rebound['points'], anchor))

    def test_early_attack_on_approach_gating_and_abort_cleanup(self):
        cfg = {'engage_on_contact_trial': True}
        state = {
            'self': {'guid': '14', 'health': 900, 'max_health': 1000, 'in_combat': False, 'ghost': False},
            'visible_objects': [],
            'event_log': [],
        }
        neutral_mob = {
            'guid': 'mob_n1', 'entry': 4142, 'health': 600, 'in_combat': False, 'target_guid': None,
        }
        # Eligible neutral mob within approach range -> allow early bridge.start_attack
        self.assertTrue(worker.should_early_start_attack(cfg, neutral_mob, state, self_guid='14', distance=18.5))
        # Mounted player (AzerothCore Unit::Attack rejects IsMounted()) -> reject
        self.assertFalse(worker.should_early_start_attack(cfg, neutral_mob, state, self_guid='14', distance=18.5, mounted=True))
        # Explicitly disabled or non-engage_on_contact_trial -> reject
        self.assertFalse(worker.should_early_start_attack({'engage_on_contact_trial': False}, neutral_mob, state, self_guid='14', distance=12.0))
        self.assertFalse(worker.should_early_start_attack({'engage_on_contact_trial': True, 'early_attack_on_approach': False}, neutral_mob, state, self_guid='14', distance=12.0))
        # Distance beyond early_attack_max_distance -> reject
        self.assertFalse(worker.should_early_start_attack(cfg, neutral_mob, state, self_guid='14', distance=42.0))
        # Already in combat -> reject
        st_combat = {'self': dict(state['self'], in_combat=True), 'visible_objects': [], 'event_log': []}
        self.assertFalse(worker.should_early_start_attack(cfg, neutral_mob, st_combat, self_guid='14', distance=12.0))
        # Target occupied by another player -> reject
        occ_mob = dict(neutral_mob, in_combat=True, target_guid='99')
        self.assertFalse(worker.should_early_start_attack(cfg, occ_mob, state, self_guid='14', distance=12.0))

        # bounded_contact calls on_abort on reapproach_limit and terminal failure, but not on ready
        aborted = []
        rec1 = []
        res1 = worker.bounded_contact(lambda i: {'branch': 'retry_contact'}, rec1, 2, on_abort=lambda r: aborted.append(r['branch']))
        self.assertEqual(res1['branch'], 'reapproach_limit')
        self.assertEqual(len(rec1), 3)
        self.assertEqual(aborted, ['reapproach_limit'])

        aborted2 = []
        rec2 = []
        res2 = worker.bounded_contact(
            lambda i: {'branch': 'retry_contact'} if i == 0 else {'branch': 'ready'},
            rec2, 2, on_abort=lambda r: aborted2.append(r['branch']),
        )
        self.assertEqual(res2['branch'], 'ready')
        self.assertEqual(aborted2, [])

        aborted3 = []
        res3 = worker.bounded_contact(
            lambda i: {'branch': 'approach_move_rejected'}, [], 2, on_abort=lambda r: aborted3.append(r['branch']),
        )
        self.assertEqual(res3['branch'], 'approach_move_rejected')
        self.assertEqual(aborted3, ['approach_move_rejected'])

    def test_predict_approach_lead_point_and_contact_gate_player_first_swing(self):
        # Wandering neutral mob moving along +X at 2.5 yd/s (10 yd over 4000ms)
        mob = {
            'guid': 'mob_roam',
            'movement': {'position_xyzo': [100.0, 0.0, 10.0, 0.0]},
            'server_motion': {
                'path_kind': 'linear',
                'spline_flags': 0,
                'received_monotonic_ms': 1000.0,
                'duration_ms': 4000.0,
                'start_xyz': [100.0, 0.0, 10.0],
                'path_xyz': [[100.0, 0.0, 10.0], [110.0, 0.0, 10.0]],
            },
        }
        here = [86.0, 0.0, 10.0]  # 14yd away -> ~2s run -> lead ~5yd ahead to x=105
        lead = worker.predict_approach_lead_point(mob, here, 1000.0, inside_fn=lambda p: p[0] <= 120.0)
        self.assertGreater(lead[0], 103.5)
        self.assertLessEqual(lead[0], 106.5)
        # If lead point exits hunting bounds, fall back to current position
        lead_oob = worker.predict_approach_lead_point(mob, here, 1000.0, inside_fn=lambda p: p[0] <= 102.0)
        self.assertAlmostEqual(lead_oob[0], 100.0, places=3)

        # Contact gate accepts freshly landed player->mob early swing as fresh melee proof when distance <= 5
        bk = session.PureNetworkBackend('early_swing_test', self_guid='14')
        bk.submitted_position = [101.0, 0.0, 10.0]
        bk.packets = [{'sequence': 50, 'monotonic_ms': 9900.0}]
        bk.stream_now = lambda: 10000.0
        mob_in_combat = {
            'guid': 'mob_roam', 'type_id': 3, 'health': 480, 'max_health': 500,
            'in_combat': True, 'target_guid': '14',
            'movement': {'position_xyzo': [104.0, 0.0, 10.0, 0.0]},
            'server_motion': {
                'path_kind': 'linear', 'spline_flags': 0,
                'received_monotonic_ms': 1000.0, 'duration_ms': 2000.0,
                'start_xyz': [100.0, 0.0, 10.0], 'path_xyz': [[100.0, 0.0, 10.0], [104.0, 0.0, 10.0]],
            },
        }
        st_hit = {
            'self': {'guid': '14', 'health': 900, 'max_health': 1000, 'in_combat': True, 'ghost': False},
            'visible_objects': [mob_in_combat],
            'event_log': [
                {'sequence': 49, 'kind': 'attack_start', 'attack': {'attacker_guid': 'mob_roam', 'target_guid': '14'}},
                {'sequence': 50, 'kind': 'attacker_state', 'attack': {'attacker_guid': '14', 'target_guid': 'mob_roam'}},
            ],
            'transport_poll': {'caught_up': True, 'polled_at_monotonic': 0.0},
            'errors': [],
        }
        bk.target = mob_in_combat
        bk.drain = lambda: st_hit
        gate = bk._contact_gate(seconds=0, min_health_ratio=0.0)
        self.assertTrue(gate['ready'])
        self.assertTrue(gate['contact']['fresh'])
        self.assertTrue(gate['contact']['recent_same_guid_melee'])
        self.assertEqual(gate['contact']['melee_sequence'], 50)

    def test_submitted_path_points_wading_and_swim_preserves_riverbed_without_weakening_guards(self):
        # Reproduce Dustwallow WP[11]->WP[12] shallow-wading ditch where Detour navmesh
        # water polygons sit at/above liquid_z (31.05) while real .map riverbed ground_z
        # drops to 29.29..28.85 (|dz| = 1.76..2.20 yd, > 1.5 yd dry-floor cap).
        anchor = [-3482.164, -3094.371, 28.963]
        raw_chunk = [
            {'x': -3482.164, 'y': -3094.371, 'z': 28.963},
            {'x': -3485.000, 'y': -3094.800, 'z': 31.050},  # Detour water-surface poly
            {'x': -3488.500, 'y': -3095.200, 'z': 31.050},  # Detour water-surface poly
            {'x': -3491.870, 'y': -3095.600, 'z': 31.050},  # Detour water-surface poly
        ]
        riverbed_pts = [
            {'x': -3482.164, 'y': -3094.371, 'z': 28.963},  # bank (dz = 0.00)
            {'x': -3485.000, 'y': -3094.800, 'z': 29.290},  # wade (dz = -1.76)
            {'x': -3488.500, 'y': -3095.200, 'z': 28.850},  # wade (dz = -2.20)
            {'x': -3491.870, 'y': -3095.600, 'z': 29.020},  # wade (dz = -2.03)
        ]
        actual = [-3491.870, -3095.600, 29.020]
        reply = {'result': {'submittedPosition': [*actual, 0.0]}}
        base_escape = {
            'origin': list(anchor),
            'points': [{'x': anchor[0], 'y': anchor[1], 'z': anchor[2]}],
            'safe_anchor': list(anchor),
        }

        # 1. Wading with per-point states + summary.wade_points keeps real riverbed path
        #    and commits without triggering RuntimeError('landing is not on submitted path').
        wade_info_with_states = {
            'solved': True,
            'had_fall': False,
            'endpoint': list(actual),
            'points': riverbed_pts,
            'states': ['ground', 'wade', 'wade', 'wade'],
            'swim_segments': [False, False, False, False],
            'summary': {'wade_points': 3, 'water_surface': 0, 'swim_legs': 0},
        }
        committed_pts = worker.submitted_path_points(raw_chunk, wade_info_with_states)
        self.assertEqual(committed_pts, riverbed_pts)
        rebound, committed = worker.commit_accepted_move(
            base_escape, raw_chunk, reply, actual, solved_info=wade_info_with_states,
        )
        self.assertEqual(committed, riverbed_pts)
        self.assertEqual(rebound['origin'], actual)
        self.assertEqual(worker.expected_landing_endpoint(raw_chunk, wade_info_with_states), actual)

        # 2. Legacy/minimal solved_info carrying only summary.wade_points (no states) also works.
        wade_info_summary_only = {
            'solved': True,
            'had_fall': False,
            'endpoint': list(actual),
            'points': riverbed_pts,
            'swim_segments': [False, False, False, False],
            'summary': {'wade_points': 3},
        }
        self.assertEqual(worker.submitted_path_points(raw_chunk, wade_info_summary_only), riverbed_pts)
        self.assertEqual(worker.expected_landing_endpoint(raw_chunk, wade_info_summary_only), actual)

        # 3. Deep swim chunk (swim_segments True) allows real swim-depth Z snap (|dz| <= 4.0 yd).
        swim_pts = [
            {'x': -3482.164, 'y': -3094.371, 'z': 28.963},
            {'x': -3485.000, 'y': -3094.800, 'z': 28.950},  # dz = -2.10
            {'x': -3488.500, 'y': -3095.200, 'z': 28.650},  # dz = -2.40
            {'x': -3491.870, 'y': -3095.600, 'z': 33.450},  # rising from seafloor to swim depth (+2.40)
        ]
        swim_info = {
            'solved': True,
            'had_fall': False,
            'endpoint': [-3491.870, -3095.600, 33.450],
            'points': swim_pts,
            'states': ['ground', 'swim', 'swim', 'swim'],
            'swim_segments': [False, True, True, True],
            'summary': {'wade_points': 0, 'water_surface': 3, 'swim_legs': 3},
        }
        self.assertEqual(worker.submitted_path_points(raw_chunk, swim_info), swim_pts)
        self.assertEqual(worker.expected_landing_endpoint(raw_chunk, swim_info), [-3491.870, -3095.600, 33.450])

        # 4. Anti-spoofing invariants remain strictly enforced:
        # 4a. Dry ground floor jump (|dz| > 1.5 yd, no wade/swim) MUST fall back to raw_chunk.
        dry_floor_jump = {
            'solved': True,
            'had_fall': False,
            'endpoint': list(actual),
            'points': riverbed_pts,
            'swim_segments': [False, False, False, False],
            'summary': {'wade_points': 0, 'water_surface': 0, 'swim_legs': 0},
        }
        self.assertEqual(worker.submitted_path_points(raw_chunk, dry_floor_jump), raw_chunk)
        self.assertEqual(worker.expected_landing_endpoint(raw_chunk, dry_floor_jump), [raw_chunk[-1]['x'], raw_chunk[-1]['y'], raw_chunk[-1]['z']])

        # 4b. Pure wading MUST reject upward hover spoofing (+2.0 yd > +1.5 yd).
        wade_hover_spoof = {
            'solved': True,
            'had_fall': False,
            'endpoint': [-3491.870, -3095.600, 33.050],
            'points': [dict(p, z=p['z'] + 2.0) if i > 0 else dict(p) for i, p in enumerate(raw_chunk)],
            'states': ['ground', 'wade', 'wade', 'wade'],
            'swim_segments': [False, False, False, False],
            'summary': {'wade_points': 3},
        }
        self.assertEqual(worker.submitted_path_points(raw_chunk, wade_hover_spoof), raw_chunk)
        self.assertEqual(worker.expected_landing_endpoint(raw_chunk, wade_hover_spoof), [raw_chunk[-1]['x'], raw_chunk[-1]['y'], raw_chunk[-1]['z']])

        # 4c. Mixed chunk: dry point (state='ground') with >1.5 yd jump MUST still be rejected.
        mixed_dry_spoof = {
            'solved': True,
            'had_fall': False,
            'endpoint': list(actual),
            'points': [dict(riverbed_pts[0], z=riverbed_pts[0]['z'] - 2.0), *riverbed_pts[1:]],
            'states': ['ground', 'wade', 'wade', 'wade'],
            'swim_segments': [False, False, False, False],
            'summary': {'wade_points': 3},
        }
        self.assertEqual(worker.submitted_path_points(raw_chunk, mixed_dry_spoof), raw_chunk)

        # 4d. Excessive drop (> 4.0 yd) or XY drift (> 0.15 yd) even in wade/swim MUST be rejected.
        wade_abyss_spoof = {
            'solved': True,
            'had_fall': False,
            'endpoint': [-3491.870, -3095.600, 26.500],
            'points': [*riverbed_pts[:-1], {'x': -3491.870, 'y': -3095.600, 'z': 26.500}],
            'states': ['ground', 'wade', 'wade', 'wade'],
            'swim_segments': [False, False, False, False],
            'summary': {'wade_points': 3},
        }
        self.assertEqual(worker.submitted_path_points(raw_chunk, wade_abyss_spoof), raw_chunk)
        self.assertEqual(worker.expected_landing_endpoint(raw_chunk, wade_abyss_spoof), [raw_chunk[-1]['x'], raw_chunk[-1]['y'], raw_chunk[-1]['z']])

        wade_xy_spoof = {
            **wade_info_with_states,
            'points': [dict(p, x=p['x'] + 0.5) for p in riverbed_pts],
        }
        self.assertEqual(worker.submitted_path_points(raw_chunk, wade_xy_spoof), raw_chunk)

        # 4e. Fall/projectile anti-spoofing (endpoint mismatch > 0.15 yd) remains intact.
        fall_mismatch = {
            'solved': True,
            'had_fall': True,
            'endpoint': [-3491.870, -3095.600, 25.000],
            'points': riverbed_pts,
        }
        self.assertEqual(worker.submitted_path_points(raw_chunk, fall_mismatch), raw_chunk)

    def test_trim_path_to_radius_never_strands_in_water_and_preserves_dry_truncation(self):
        import os
        from agent_wow_liquid import OutdoorLiquidMap
        from agent_wow_spawn_patrol import SpawnPatrolMemory

        class FakeLiquid:
            def __init__(self, depth_fn):
                self._depth_fn = depth_fn

            def terrain_sample(self, x, y):
                return {'water_depth': float(self._depth_fn(x, y))}

        # 1. Pure dry path keeps exact original early-arrival truncation (both liquid=None and dry liquid).
        dry_dest = [20.0, 0.0, 30.0]
        dry_path = [{'x': float(i), 'y': 0.0, 'z': 30.0} for i in range(21)]
        dry_liquid = FakeLiquid(lambda x, y: 0.0)
        trimmed_no_liq = worker.trim_path_to_radius(dry_path, dry_dest, 10.0)
        trimmed_dry_liq = worker.trim_path_to_radius(dry_path, dry_dest, 10.0, liquid=dry_liquid)
        self.assertEqual(trimmed_no_liq, dry_path[:11])
        self.assertEqual(trimmed_dry_liq, dry_path[:11])

        # 2. Pond crossing to dry bank whose shore extends >= 1.5 yd before dest:
        #    water in x=[3..12], dry shore from x=13..20, dest at x=20, radius=12.75.
        #    Must NOT stop in water (x=8..12) or right on shoreline lip (x=13, 1 yd from wet);
        #    must stop safely inland on dry ground (x=14, 2 yd from last wet point x=12).
        pond_early_shore = FakeLiquid(lambda x, y: 1.5 if 3.0 <= x <= 12.0 else 0.0)
        trimmed_shore = worker.trim_path_to_radius(dry_path, dry_dest, 12.75, liquid=pond_early_shore)
        self.assertEqual(trimmed_shore[-1]['x'], 14.0)
        self.assertEqual(pond_early_shore.terrain_sample(trimmed_shore[-1]['x'], 0.0)['water_depth'], 0.0)

        # 3. Deep-water destination (e.g. WP05 depth=1.64 or WP31 depth=1.38) approached from
        #    dry shore or shallower water MUST NOT push deeper into water.
        deep_dest_liquid = FakeLiquid(lambda x, y: 0.0 if x <= 11.0 else (1.1 if x <= 16.0 else 1.6))
        trimmed_dry_to_deep = worker.trim_path_to_radius(dry_path, dry_dest, 10.0, liquid=deep_dest_liquid)
        self.assertEqual(trimmed_dry_to_deep[-1]['x'], 10.0)
        trimmed_shallow_to_deep = worker.trim_path_to_radius(dry_path, dry_dest, 6.0, liquid=deep_dest_liquid)
        self.assertEqual(trimmed_shallow_to_deep[-1]['x'], 14.0)

        # 4. Real Dustwallow WP24 -> new WP25 ([-3413.493,-3214.158] -> [-3401.682,-3200.444]) reproduction:
        #    without liquid guard it stopped mid-pond (depth ~1.56 yd); with liquid guard it advances
        #    onto the dry east bank (depth == 0.0) where spot:27 -> spot:28 passes.
        wp24 = [-3413.493, -3214.158, 30.34277]
        wp25 = [-3401.682, -3200.444, 30.47256]
        wp26 = [-3414.802, -3158.41, 39.80511]
        pond_path = [
            {
                'x': wp24[0] + (wp25[0] - wp24[0]) * (i / 36.0),
                'y': wp24[1] + (wp25[1] - wp24[1]) * (i / 36.0),
                'z': 30.65,
            }
            for i in range(37)
        ]
        maps_dir = Path(os.environ.get('AGENT_WOW_MAPS', '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps'))
        if (maps_dir / '0013838.map').is_file():
            real_liquid = OutdoorLiquidMap(maps_dir, 1)
        else:
            # Fallback synthetic profile matching the real Dustwallow pond depths along WP24 -> WP25.
            def _pond_depth(x, y):
                d_dest = math.hypot(x - wp25[0], y - wp25[1])
                if d_dest <= 0.6 or d_dest >= 17.5:
                    return 0.0
                if d_dest <= 2.0:
                    return 0.25
                return 1.6
            real_liquid = FakeLiquid(_pond_depth)

        legacy_trimmed = worker.trim_path_to_radius(pond_path, wp25, 12.75)
        legacy_depth = (real_liquid.terrain_sample(legacy_trimmed[-1]['x'], legacy_trimmed[-1]['y']) or {}).get('water_depth', 0.0)
        self.assertGreater(legacy_depth, 1.0)

        fixed_trimmed = worker.trim_path_to_radius(pond_path, wp25, 12.75, liquid=real_liquid)
        fixed_end = fixed_trimmed[-1]
        fixed_depth = (real_liquid.terrain_sample(fixed_end['x'], fixed_end['y']) or {}).get('water_depth', 0.0)
        self.assertEqual(fixed_depth, 0.0)
        self.assertLessEqual(math.hypot(fixed_end['x'] - wp25[0], fixed_end['y'] - wp25[1]), 0.5)

        # 5. SpawnPatrolMemory with liquid must NOT mark dry spot:27 arrived/visited while standing
        #    in the pond after combat (e.g. [-3407.211, -3210.1387], dist=11.1 yd <= 15.0 yd).
        patrol_data = {
            'bounds': [-3605, -3320, -3295, -2925],
            'min_patrol_spots': 2,
            'spot_radius': 20.0,
            'attack_radius': 30.0,
            'sweep_ids': [26, 27, 28],
            'spots': [
                {'id': 26, 'pos': wp24, 'nav_pos': wp24},
                {'id': 27, 'pos': wp25, 'nav_pos': wp25},
                {'id': 28, 'pos': wp26, 'nav_pos': wp26},
            ],
        }
        mem = SpawnPatrolMemory.from_dict(patrol_data, liquid=real_liquid)
        mem.sweep_cursor = 1  # pointing at spot:27
        pond_here = [-3407.211, -3210.1387, 28.815897]
        self.assertGreater((real_liquid.terrain_sample(pond_here[0], pond_here[1]) or {}).get('water_depth', 0.0), 1.0)
        dest_from_pond = mem.next_destination(pond_here, now=100.0)
        self.assertIsNotNone(dest_from_pond)
        self.assertEqual(dest_from_pond['key'], 'spot:27')
        self.assertIsNone(mem._spot_by_id(27)['last_visited_at'])

        # Once on the dry east bank at WP25, spot:27 IS marked visited and sweep advances to spot:28.
        dest_from_bank = mem.next_destination(wp25, now=105.0)
        self.assertIsNotNone(dest_from_bank)
        self.assertEqual(dest_from_bank['key'], 'spot:28')
        self.assertEqual(mem._spot_by_id(27)['last_visited_at'], 105.0)

        # 6. When resident Detour nav + maps/mmaps are present (WSL), verify the real WP24 -> WP25
        #    trimmed landing point routes directly to spot:28 with 100% PASS.
        resident_nav = ROOT / '.cache/region_nav_resident'
        mmaps_dir = Path(os.environ.get('AGENT_WOW_MMAPS', '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'))
        if resident_nav.is_file() and mmaps_dir.is_dir() and (maps_dir / '0013838.map').is_file():
            old_ab = os.environ.get('AGENT_WOW_NAV_CORRIDOR_AB')
            old_flags = os.environ.get('AGENT_WOW_NAV_INCLUDE_FLAGS')
            os.environ['AGENT_WOW_NAV_CORRIDOR_AB'] = '1'
            os.environ['AGENT_WOW_NAV_INCLUDE_FLAGS'] = '13'
            from agent_wow_direct_escape import surface as nav_surface
            import agent_wow_session as sess
            densify_cls = next(
                getattr(sess, n) for n in dir(sess) if hasattr(getattr(sess, n), '_densify')
            )
            fake_backend = type('FakeNavBackend', (), {
                '_densify': staticmethod(densify_cls._densify),
                'cursor': 0,
                'drain': lambda self: {
                    'connected': True,
                    'transport_poll': {'caught_up': True},
                    'errors': [],
                    'visible_objects': [],
                    'self': {'guid': '14', 'health': 1600, 'max_health': 1600, 'in_combat': False, 'ghost': False},
                },
            })()
            fake_backend._nav = worker.ObservedNav(
                fake_backend, resident_nav, mmaps_dir, lambda *a: None, persistent=True, map_id=1
            )
            try:
                fake_backend._nav.reset()
                real_ps = nav_surface(fake_backend, wp24, wp25)
                real_trimmed = worker.trim_path_to_radius(real_ps, wp25, 12.75, liquid=real_liquid)
                land = real_trimmed[-1]
                land_sample = real_liquid.terrain_sample(land['x'], land['y']) or {}
                self.assertEqual(land_sample.get('water_depth', 0.0), 0.0)
                land_z = land_sample.get('ground_z', land['z'])
                fake_backend._nav.reset()
                next_ps = nav_surface(fake_backend, [land['x'], land['y'], land_z], wp26)
                self.assertGreater(len(next_ps), 10)
            finally:
                fake_backend._nav.close()
                if old_ab is None:
                    os.environ.pop('AGENT_WOW_NAV_CORRIDOR_AB', None)
                else:
                    os.environ['AGENT_WOW_NAV_CORRIDOR_AB'] = old_ab
                if old_flags is None:
                    os.environ.pop('AGENT_WOW_NAV_INCLUDE_FLAGS', None)
                else:
                    os.environ['AGENT_WOW_NAV_INCLUDE_FLAGS'] = old_flags

    def test_accepted_prefix_segment_projection_mid_stop_and_strict_offpath_reject(self):
        """Bug 1A: stun/slow/daze mid-segment landing projects onto [p[i], p[i+1]] strictly (<=0.12yd, t in [0,1])."""
        from agent_wow_accepted_escape import accepted_prefix, bind_reverse

        anchor = [-7168.0, -3778.0, 8.37]
        origin = [-7160.0, -3778.0, 8.50]
        p1 = {'x': -7152.0, 'y': -3778.0, 'z': 8.70}
        p2 = {'x': -7144.0, 'y': -3778.0, 'z': 8.90}
        p3 = {'x': -7136.0, 'y': -3778.0, 'z': 9.10}
        chunk = [
            {'x': origin[0], 'y': origin[1], 'z': origin[2]},
            p1,
            p2,
            p3,
        ]
        base_escape = {
            'origin': list(origin),
            'points': [
                {'x': origin[0], 'y': origin[1], 'z': origin[2]},
                {'x': anchor[0], 'y': anchor[1], 'z': anchor[2]},
            ],
            'safe_anchor': list(anchor),
            'source': 'prepared',
        }

        # 1) Exact midpoint between p1 and p2 (e.g. Crystal Flash stun mid-segment) MUST PASS
        #    and exclude the unwalked tail [p2, p3].
        mid_12 = [
            0.5 * (p1['x'] + p2['x']),
            0.5 * (p1['y'] + p2['y']),
            0.5 * (p1['z'] + p2['z']),
        ]
        visited = accepted_prefix(chunk, origin, [{'result': {'submittedPosition': [*mid_12, 0.0]}}])
        self.assertLessEqual(math.dist(worker.xyz(visited[-1]), mid_12), 1e-6)
        self.assertFalse(any(math.dist(worker.xyz(pt), worker.xyz(p2)) < 0.5 for pt in visited))
        self.assertFalse(any(math.dist(worker.xyz(pt), worker.xyz(p3)) < 0.5 for pt in visited))
        rebound = bind_reverse(base_escape, visited, mid_12)
        self.assertEqual(rebound['origin'], mid_12)
        self.assertLessEqual(math.dist(worker.xyz(rebound['points'][0]), mid_12), 1e-6)
        self.assertLessEqual(math.dist(worker.xyz(rebound['points'][-1]), anchor), 1e-6)

        # 2) Small perpendicular offset within tolerance (0.08 yd <= 0.12 yd, t=0.5) MUST PASS.
        near_mid = [mid_12[0], mid_12[1] + 0.08, mid_12[2]]
        visited_near = accepted_prefix(chunk, origin, [{'result': {'submittedPosition': [*near_mid, 0.0]}}])
        self.assertLessEqual(math.dist(worker.xyz(visited_near[-1]), near_mid), 1e-6)

        # 3) Off-path landings (> 0.25 yd lateral, > 0.15 yd vertical, or beyond segment t > 1 / t < 0)
        #    MUST STILL BE STRICTLY REJECTED.
        for bad_land in (
            [mid_12[0], mid_12[1] + 0.26, mid_12[2]],
            [mid_12[0], mid_12[1], mid_12[2] + 0.26],
            [mid_12[0], mid_12[1], mid_12[2] + 0.15],
            [p3['x'] + 0.30, p3['y'], p3['z']],
            [origin[0] - 0.30, origin[1], origin[2]],
        ):
            with self.assertRaisesRegex(RuntimeError, 'landing is not on submitted path'):
                accepted_prefix(chunk, origin, [{'result': {'submittedPosition': [*bad_land, 0.0]}}])

    def test_finally_retreat_recalibrate_escape_origin_mismatch_no_assertion_error(self):
        """Bug 1B: mismatched escape['origin'] in finally/retreat recalibrates cleanly without AssertionError."""
        anchor = [-7168.0, -3778.0, 8.37]

        def _line(a, b, step=4.0):
            n = max(1, int(math.ceil(math.dist(a, b) / step)))
            return [
                {'x': a[0] + (b[0] - a[0]) * i / n,
                 'y': a[1] + (b[1] - a[1]) * i / n,
                 'z': a[2] + (b[2] - a[2]) * i / n}
                for i in range(n + 1)
            ]

        stale_origin = [-7140.0, -3778.0, 9.0]
        esc_pts = _line(stale_origin, anchor)
        stale_escape = {
            'origin': list(stale_origin),
            'points': esc_pts,
            'safe_anchor': list(anchor),
            'source': 'stale_before_exception',
        }

        # 1) Actual position lies on a segment of escape['points'] (e.g. 10 yd forward along escape) ->
        #    trims cleanly onto escape['points'] with zero replanning and no AssertionError.
        on_seg_actual = [
            0.5 * (esc_pts[2]['x'] + esc_pts[3]['x']),
            0.5 * (esc_pts[2]['y'] + esc_pts[3]['y']),
            0.5 * (esc_pts[2]['z'] + esc_pts[3]['z']),
        ]
        recal_seg, info_seg = worker.recalibrate_retreat_escape(
            stale_escape, on_seg_actual, anchor, replan_fn=None,
        )
        self.assertIsNotNone(info_seg)
        self.assertEqual(info_seg['mode'], 'recalibrated_on_escape_polyline')
        self.assertEqual(recal_seg['origin'], on_seg_actual)
        self.assertTrue(worker.validate_escape_points(recal_seg['points'], on_seg_actual, anchor))

        # 2) Actual position is off stale escape['origin'] by ~14 yd (e.g. after mid-move exception) ->
        #    invokes replan_fn to rebuild verified route from actual to anchor; never AssertionError.
        displaced_actual = [-7128.0, -3770.0, 9.2]
        replan_calls = []

        def _replan(cur_act):
            replan_calls.append(list(cur_act))
            pts = _line(cur_act, anchor)
            return (
                {'origin': list(cur_act), 'points': pts, 'safe_anchor': list(anchor), 'source': 'detour_recalibrated'},
                {'mode': 'detour_recalibrated', 'source': 'detour_recalibrated'},
            )

        recal_rep, info_rep = worker.recalibrate_retreat_escape(
            stale_escape, displaced_actual, anchor, replan_fn=_replan,
        )
        self.assertEqual(len(replan_calls), 1)
        self.assertEqual(replan_calls[0], displaced_actual)
        self.assertEqual(recal_rep['origin'], displaced_actual)
        self.assertTrue(worker.validate_escape_points(recal_rep['points'], displaced_actual, anchor))
        self.assertGreater(info_rep['origin_gap'], 10.0)

        # 3) Missing escape / failed replan fails closed with RuntimeError (NEVER AssertionError or loop).
        with self.assertRaisesRegex(RuntimeError, 'retreat escape'):
            worker.recalibrate_retreat_escape(stale_escape, displaced_actual, anchor, replan_fn=None)
        with self.assertRaisesRegex(RuntimeError, 'retreat escape missing'):
            worker.recalibrate_retreat_escape(None, displaced_actual, anchor, replan_fn=None)

    def test_field_leash_retreat_resumes_after_partial_stun_and_rejects_offpath_or_stall(self):
        """Bug 2: field_leash_retreat accepts on-path mid-chunk stun stop, waits out stun, resumes, and fails closed off-path/stalled."""
        orig_cfg = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig_cfg)
        worker.configure('fixture_tanaris_partial_leash', ROOT / 'data/stages/40_43_tanaris_manual.json', char_guid='14')

        anchor = [-7168.0, -3778.0, 8.37]
        start = [-7118.0, -3778.0, 8.37]

        def _line(a, b, step=5.0):
            n = max(1, int(math.ceil(math.dist(a, b) / step)))
            return [
                {'x': a[0] + (b[0] - a[0]) * i / n,
                 'y': a[1] + (b[1] - a[1]) * i / n,
                 'z': a[2] + (b[2] - a[2]) * i / n}
                for i in range(n + 1)
            ]

        base_pts = _line(start, anchor, step=5.0)

        def _make_state(in_combat, hp=1800, ghost=False):
            return {
                'connected': True,
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [],
                'self': {
                    'guid': '14',
                    'level': 40,
                    'health': hp,
                    'max_health': 1909,
                    'in_combat': in_combat,
                    'ghost': ghost,
                },
            }

        # 1) Stunned mid-chunk (t=0.5 on segment 1->2), then 2 zero-progress ticks while stunned,
        #    then stun clears and next chunk reaches safe field leash position -> PASS!
        pos_box = {'pos': list(start)}
        esc_box = {'esc': {'origin': list(start), 'points': list(base_pts), 'safe_anchor': list(anchor), 'source': 'test'}}
        t_now = [0.0]
        call_n = [0]
        moves_rec = []

        def _stun_rpc(method, params):
            if method != 'bridge.follow_path':
                return {'result': {'ok': True}}
            call_n[0] += 1
            pts = params['points']
            if call_n[0] == 1:
                # Stopped halfway between pts[1] and pts[2] due to Crystal Flash stun.
                mid = [
                    0.5 * (pts[1]['x'] + pts[2]['x']),
                    0.5 * (pts[1]['y'] + pts[2]['y']),
                    0.5 * (pts[1]['z'] + pts[2]['z']),
                ]
                return {'result': {'submittedPosition': [*mid, 0.0]}}
            if call_n[0] in (2, 3):
                # Still stunned: bridge returns current pos with 0 displacement.
                return {'result': {'submittedPosition': [*pos_box['pos'], 0.0]}}
            # Stun expired: complete the chunk!
            end_pt = pts[-1]
            return {'result': {'submittedPosition': [end_pt['x'], end_pt['y'], end_pt['z'], 0.0]}}

        def _drain_stun():
            # Out of combat once character has retreated >= 25 yd from start.
            dist_from_start = math.dist(pos_box['pos'], start)
            return _make_state(in_combat=(dist_from_start < 25.0))

        resumed, rec = worker.execute_field_leash_retreat_and_resume(
            reason='incoming encounter not eligible for continued combat',
            kills_so_far=1,
            anchor=anchor,
            self_guid='14',
            hostile=set(),
            deadline=1000.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos_box['pos'],
            set_pos=lambda p: pos_box.__setitem__('pos', list(p[:3])),
            get_escape=lambda: esc_box['esc'],
            set_escape=lambda e: esc_box.__setitem__('esc', e),
            drain_fn=_drain_stun,
            rpc_fn=_stun_rpc,
            stream_now_fn=lambda: int(t_now[0] * 1000),
            wait_recovery_fn=lambda *_a, **_kw: ('ready', {}),
            return_to_bounds_fn=lambda: (True, {'status': 'ok'}),
            inside_fn=lambda _p: True,
            record_move_fn=lambda phase, h, ch, act: moves_rec.append((phase, list(h), list(act))),
            clock=lambda: t_now[0],
            wall_clock=lambda: t_now[0],
            sleep=lambda s: t_now.__setitem__(0, t_now[0] + float(s)),
        )
        self.assertTrue(resumed)
        self.assertTrue(rec['leashed_in_field'])
        self.assertEqual(rec['partial_stops'], 3)
        self.assertGreaterEqual(rec['chunks_retreated'], 2)
        self.assertGreaterEqual(rec['distance_retreated'], 25.0)
        # Zero-progress stunned ticks must not pollute moves_rec.
        self.assertEqual(len(moves_rec), 2)

        # 2) Off-path partial landing (> 0.25 yd off submitted chunk) MUST STILL FAIL CLOSED.
        pos_off = {'pos': list(start)}
        esc_off = {'esc': {'origin': list(start), 'points': list(base_pts), 'safe_anchor': list(anchor), 'source': 'test'}}
        t_off = [0.0]

        def _offpath_rpc(method, params):
            if method != 'bridge.follow_path':
                return {'result': {'ok': True}}
            pts = params['points']
            bad = [0.5 * (pts[1]['x'] + pts[2]['x']), pts[1]['y'] + 0.50, pts[1]['z']]
            return {'result': {'submittedPosition': [*bad, 0.0]}}

        with self.assertRaisesRegex(RuntimeError, 'partial field leash recovery endpoint; retain owner'):
            worker.execute_field_leash_retreat_and_resume(
                reason='incoming encounter not eligible for continued combat',
                kills_so_far=1,
                anchor=anchor,
                self_guid='14',
                hostile=set(),
                deadline=1000.0,
                stop_requested={'reason': None},
                get_pos=lambda: pos_off['pos'],
                set_pos=lambda p: pos_off.__setitem__('pos', list(p[:3])),
                get_escape=lambda: esc_off['esc'],
                set_escape=lambda e: esc_off.__setitem__('esc', e),
                drain_fn=lambda: _make_state(in_combat=True),
                rpc_fn=_offpath_rpc,
                stream_now_fn=lambda: int(t_off[0] * 1000),
                wait_recovery_fn=lambda *_a, **_kw: ('ready', {}),
                return_to_bounds_fn=lambda: (True, {'status': 'ok'}),
                inside_fn=lambda _p: True,
                clock=lambda: t_off[0],
                wall_clock=lambda: t_off[0],
                sleep=lambda s: t_off.__setitem__(0, t_off[0] + float(s)),
            )

        # 3) Permanent zero-progress root/stall MUST terminate cleanly via stall budget (never infinite loop).
        pos_st = {'pos': list(start)}
        esc_st = {'esc': {'origin': list(start), 'points': list(base_pts), 'safe_anchor': list(anchor), 'source': 'test'}}
        t_st = [0.0]
        stall_calls = [0]

        def _always_rooted_rpc(method, params):
            if method != 'bridge.follow_path':
                return {'result': {'ok': True}}
            stall_calls[0] += 1
            return {'result': {'submittedPosition': [*pos_st['pos'], 0.0]}}

        with self.assertRaisesRegex(RuntimeError, 'partial field leash recovery stalled; retain owner'):
            worker.execute_field_leash_retreat_and_resume(
                reason='incoming encounter not eligible for continued combat',
                kills_so_far=1,
                anchor=anchor,
                self_guid='14',
                hostile=set(),
                deadline=1000.0,
                stop_requested={'reason': None},
                get_pos=lambda: pos_st['pos'],
                set_pos=lambda p: pos_st.__setitem__('pos', list(p[:3])),
                get_escape=lambda: esc_st['esc'],
                set_escape=lambda e: esc_st.__setitem__('esc', e),
                drain_fn=lambda: _make_state(in_combat=True),
                rpc_fn=_always_rooted_rpc,
                stream_now_fn=lambda: int(t_st[0] * 1000),
                wait_recovery_fn=lambda *_a, **_kw: ('ready', {}),
                return_to_bounds_fn=lambda: (True, {'status': 'ok'}),
                inside_fn=lambda _p: True,
                clock=lambda: t_st[0],
                wall_clock=lambda: t_st[0],
                sleep=lambda s: t_st.__setitem__(0, t_st[0] + float(s)),
            )
        self.assertLessEqual(stall_calls[0], worker.MAX_CONSECUTIVE_PARTIAL_RETREAT_STALLS)

    def test_tanaris_manual_high_prepull_and_hard_fight_incoming_decisions(self):
        """Tanaris manual stages enforce high pre-pull HP (0.82/0.78) and stand-and-fight 1v1/1v2 instead of self_hp_not_above_enemy retreats."""
        orig_cfg = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig_cfg)

        for rel in (
            'data/stages/40_43_tanaris_manual.json',
            'data/stages/43_46_tanaris_manual.json',
            'data/stages/47_49_tanaris_manual.json',
        ):
            spec = json.loads((ROOT / rel).read_text(encoding='utf-8'))
            self.assertEqual(spec['pre_pull_hp_ratio'], 0.82)
            self.assertEqual(spec['search_hp_ratio'], 0.82)
            self.assertEqual(spec['search_move_hp_ratio'], 0.78)
            self.assertEqual(spec['consumables']['eat_below_hp_ratio'], 0.78)
            self.assertEqual(spec['consumables']['stop_hp_ratio'], 0.90)
            self.assertEqual(spec['max_simultaneous_attackers'], 2)
            self.assertEqual(spec['multi_attacker_floor_ratio'], 0.25)
            self.assertEqual(spec['multi_attacker_engage_min_ratio'], 0.48)
            self.assertEqual(spec['multi_attacker_max_level_delta'], 5)
            self.assertEqual(spec['max_defend_level_delta'], 5)

        worker.configure('fixture_tanaris_hard_fight', ROOT / 'data/stages/40_43_tanaris_manual.json', char_guid='14')
        self.assertEqual(worker.search_hp_ratio(), 0.82)
        self.assertEqual(worker.search_move_hp_ratio(), 0.78)
        self.assertEqual(worker.target_engage_min_ratio(40, 42), 0.82)
        self.assertEqual(worker.target_engage_min_ratio(40, 43), 0.82)

        here = [-7123.0, -3610.0, 8.0]
        escape = {'origin': list(here), 'points': [dict(zip('xyz', here))]}

        def make_state(self_hp, attackers):
            vis = []
            evs = []
            for idx, (guid, entry, lv, hp) in enumerate(attackers, 1):
                vis.append({
                    'guid': guid,
                    'type_id': 3,
                    'entry': entry,
                    'level': lv,
                    'rank': 0,
                    'health': hp,
                    'max_health': hp,
                    'movement': {'position_xyzo': [here[0] + 2.0, here[1], here[2], 0.0]},
                    'server_motion': {'end': [here[0] + 2.0, here[1], here[2]], 'start': [here[0] + 2.0, here[1], here[2]], 'start_ms': 0, 'duration_ms': 0},
                })
                evs.append({'sequence': idx, 'kind': 'attack_start', 'attack': {'attacker_guid': guid, 'target_guid': '14'}})
            return {
                'self': {'guid': '14', 'level': 40, 'health': self_hp, 'max_health': 1909, 'in_combat': True, 'ghost': False},
                'visible_objects': vis,
                'transport_poll': {'caught_up': True},
                'errors': [],
                'event_log': evs,
            }

        # Exact r3_s1 Event 1 & 3: 1229/1909 (64.4%) vs Lv43 Glasshide Basilisk (2060 HP) -> engage!
        dec, det = worker.evaluate_recovery_incoming(
            make_state(1229, [('b1', 5419, 43, 2060)]), here, escape, 680, lambda s, g: True, 0
        )
        self.assertEqual((dec, det['reason']), ('engage', 'healthy_single_near_level_attacker'))

        # Exact r3_s1 Event 2: 966/1909 (50.6%) vs Lv41 Scorpid Hunter (1903 HP) -> engage!
        dec, det = worker.evaluate_recovery_incoming(
            make_state(966, [('s1', 5422, 41, 1903)]), here, escape, 680, lambda s, g: True, 0
        )
        self.assertEqual((dec, det['reason']), ('engage', 'healthy_single_near_level_attacker'))

        # 1v2 ADD at 50.0% HP (955/1909) vs Lv43 Basilisk + Lv42 Hyena -> stand and fight!
        dec, det = worker.evaluate_recovery_incoming(
            make_state(955, [('b1', 5419, 43, 2060), ('h1', 5425, 42, 1980)]), here, escape, 680, lambda s, g: True, 0
        )
        self.assertEqual((dec, det['reason']), ('engage', 'healthy_two_ordinary_attackers'))

        # 1v3 ADD (exceeds max_simultaneous_attackers=2) -> retreat!
        dec, det = worker.evaluate_recovery_incoming(
            make_state(1600, [('b1', 5419, 43, 2060), ('h1', 5425, 42, 1980), ('r1', 5428, 41, 1900)]),
            here, escape, 680, lambda s, g: True, 0
        )
        self.assertEqual(dec, 'retreat')

        # Below combat_floor (650 <= 680) -> still retreat safely!
        dec, det = worker.evaluate_recovery_incoming(
            make_state(650, [('s1', 5422, 41, 1903)]), here, escape, 680, lambda s, g: True, 0
        )
        self.assertEqual((dec, det['reason']), ('retreat', 'unsafe_recovery_state'))

    def test_slowed_stand_and_fight_blocks_retreat_on_ordinary_mobs_but_retreats_on_elite_or_overlevel(self):
        orig_cfg = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig_cfg)
        worker.configure('fixture_slow_stand', ROOT / 'data/stages/43_46_tanaris_manual.json', char_guid='14')

        here = [-8200.0, -4050.0, 10.5]
        escape = {'origin': list(here), 'points': [dict(zip('xyz', here))]}
        proof = types.SimpleNamespace(terminal='alive', recovery_required=False, reasons=())
        proof_low = types.SimpleNamespace(terminal='alive', recovery_required=True, reasons=('actual100',))

        def mk_state(self_hp, mobs, *, run_speed=7.0, rooted=False):
            vis = []
            evs = []
            for idx, (guid, entry, lv, hp, rank) in enumerate(mobs, 1):
                vis.append({
                    'guid': guid, 'type_id': 3, 'entry': entry, 'level': lv, 'rank': rank,
                    'health': hp, 'max_health': 2200, 'health_transmitted': True,
                    'in_combat': True, 'target_guid': '14',
                    'movement': {'position_xyzo': [here[0] + 2.5, here[1], here[2], 0.0]},
                })
                evs.append({'sequence': idx, 'kind': 'attack_start', 'attack': {'attacker_guid': guid, 'target_guid': '14'}})
            return {
                'self': {
                    'guid': '14', 'level': 43, 'health': self_hp, 'max_health': 2131,
                    'in_combat': True, 'ghost': False, 'run_speed': run_speed, 'rooted': rooted,
                },
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': vis,
                'event_log': evs,
            }

        three_ordinary = [('m1', 5426, 44, 1900, 0), ('m2', 5426, 45, 2100, 0), ('m3', 5423, 44, 2000, 0)]
        # 1) Normal speed (7.0) vs 3 ordinary mobs -> still triggers refresh_multi_attacker_retreat
        st_fast = mk_state(1500, three_ordinary, run_speed=7.0)
        stopped_fast, _ = worker.evaluate_refresh_guard(
            st_fast, 'm1', proof, 1000, 9999.0, 100.0, 760, True, lambda s, g: False, 10,
        )
        self.assertIsNotNone(stopped_fast)
        self.assertEqual(stopped_fast[0], 'refresh_multi_attacker_retreat')

        # 2) Slowed run_speed (< 6.5) vs 3 ordinary mobs -> PROHIBITS retreat, fires stand-and-fight!
        stand_events = []
        st_slow = mk_state(1500, three_ordinary, run_speed=4.2)
        stopped_slow, _ = worker.evaluate_refresh_guard(
            st_slow, 'm1', proof, 1000, 9999.0, 100.0, 760, True, lambda s, g: False, 11,
            on_stand_and_fight=stand_events.append,
        )
        self.assertIsNone(stopped_slow)
        self.assertEqual(len(stand_events), 1)
        self.assertTrue(stand_events[0]['stand_and_fight_slowed'])
        self.assertEqual(stand_events[0]['reason'], 'run_speed_slowed')

        # 3) Known slow aura (7992 Slowing Poison / 3604 Tendon Rip / 1604 Dazed) even if run_speed missing -> stand and fight at low HP too!
        st_aura = mk_state(500, three_ordinary, run_speed=7.0)
        auras_7992 = {0: {'spell': 7992, 'expires': 999999.0}}
        stand_aura_events = []
        stopped_aura, _ = worker.evaluate_refresh_guard(
            st_aura, 'm1', proof_low, 1000, 9999.0, 100.0, 760, True, lambda s, g: False, 12,
            active_auras=auras_7992, on_stand_and_fight=stand_aura_events.append,
        )
        self.assertIsNone(stopped_aura)
        self.assertTrue(any(e.get('reason') == 'slow_aura' for e in stand_aura_events))

        # 4) classify_non_dead_post_fight & evaluate_recovery_incoming & should_handoff_post_kill_attacker also stay in fight when slowed
        act = worker.classify_non_dead_post_fight(
            st_slow, self_guid='14', progression=True, healthy=False,
            add_trial=True, engage_on_contact=True, encounter_fn=lambda s, g: False,
        )
        self.assertEqual(act, 'combat_handoff')
        dec, det = worker.evaluate_recovery_incoming(st_slow, here, escape, 760, lambda s, g: False, 1000)
        self.assertEqual((dec, det['reason']), ('engage', 'stand_and_fight_slowed'))
        can_ho, low_ho = worker.should_handoff_post_kill_attacker(
            st_aura, self_guid='14', encounter_fn=lambda s, g: False, base_floor=760, active_auras=auras_7992,
        )
        self.assertEqual((can_ho, low_ho), (True, True))

        # 5) Elite attacker or over-level attacker (> self + max_defend_level_delta=4 -> Lv48) MUST STILL RETREAT even when slowed!
        st_elite = mk_state(1500, [('m1', 5426, 44, 1900, 0), ('e1', 5426, 44, 5000, 1)], run_speed=4.2)
        stopped_elite, _ = worker.evaluate_refresh_guard(
            st_elite, 'm1', proof, 1000, 9999.0, 100.0, 760, True, lambda s, g: False, 13,
        )
        self.assertIsNotNone(stopped_elite)
        self.assertEqual(stopped_elite[0], 'refresh_multi_attacker_retreat')

        st_over = mk_state(1500, [('m1', 5426, 48, 2600, 0), ('m2', 5426, 44, 1900, 0)], run_speed=4.2)
        stopped_over, _ = worker.evaluate_refresh_guard(
            st_over, 'm1', proof, 1000, 9999.0, 100.0, 760, True, lambda s, g: False, 14,
        )
        self.assertIsNotNone(stopped_over)
        self.assertEqual(stopped_over[0], 'refresh_multi_attacker_retreat')

    def test_recovery_temporary_cc_face_rejected_waits_for_cc_and_syncs_unroot_vertical_z(self):
        orig_cfg = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig_cfg)
        worker.configure('fixture_r12_cc', ROOT / 'data/stages/40_43_tanaris_manual.json', char_guid='14')

        # Exact r12_s1 (02:08:05-02:08:11) coordinates & Lv42 5419 Glasshide Basilisk
        here_pre = [-7227.0776, -3454.1267, 19.85497]
        here_unroot = [-7227.0776, -3454.1267, 18.729204]  # 1.126yd vertical settle on 0x0EA unroot
        escape = {'origin': list(here_pre), 'points': [dict(zip('xyz', here_pre)), {'x': -7220.0, 'y': -3460.0, 'z': 15.0}]}

        def mk_basilisk_state(hp, *, stunned=False, rooted=False, mobs=None):
            mob_list = mobs if mobs is not None else [('b1', 5419, 42, 2000, 0)]
            vis = [
                {
                    'guid': g, 'type_id': 3, 'entry': ent, 'level': lv, 'rank': r,
                    'health': mhp, 'max_health': 2100, 'health_transmitted': True,
                    'in_combat': True, 'target_guid': '14',
                    'movement': {'position_xyzo': [-7227.92, -3455.68, 20.31, 0.0]},
                }
                for g, ent, lv, mhp, r in mob_list
            ]
            evs = [
                {'sequence': idx, 'kind': 'attack_start', 'attack': {'attacker_guid': g, 'target_guid': '14'}}
                for idx, (g, _ent, _lv, _mhp, _r) in enumerate(mob_list, 1)
            ]
            return {
                'self': {
                    'guid': '14', 'level': 42, 'health': hp, 'max_health': 2075,
                    'in_combat': True, 'ghost': False, 'run_speed': 7.0,
                    'stunned': stunned, 'crowd_controlled': stunned,
                    'rooted': rooted, 'movement_blocked': bool(stunned or rooted),
                },
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': vis,
                'event_log': evs,
            }

        # 1) While stunned by Crystal Flash (5106) at 1939/2075 HP after face_rejected -> wait patiently up to 8s!
        st_stun = mk_basilisk_state(1939, stunned=True, rooted=True)
        act_wait, det_wait = worker.evaluate_reconcile_incoming_action(
            st_stun, here_pre, escape,
            self_guid='14', health_floor=420, encounter_fn=lambda s, g: True, now_ms=1000,
            cc_wait_elapsed=4.5, cc_wait_budget=8.0, recent_face_rejected=True,
        )
        self.assertEqual(act_wait, 'wait')
        self.assertTrue(det_wait.get('cc_wait'))
        self.assertEqual(det_wait.get('reason'), 'temporary_cc_wait')

        # 2) When Crystal Flash breaks (unroot drops Z by 1.126yd) at 1897/2075 HP -> NO unsafe_recovery_state!
        synced_esc, was_synced = worker.sync_escape_vertical_origin(escape, here_unroot)
        self.assertTrue(was_synced)
        self.assertAlmostEqual(synced_esc['origin'][2], here_unroot[2], places=4)

        st_free = mk_basilisk_state(1897, stunned=False, rooted=False)
        dec_free, det_free = worker.evaluate_recovery_incoming(
            st_free, here_unroot, escape, 420, lambda s, g: True, 1000,
        )
        self.assertEqual(dec_free, 'engage')
        act_contact, det_contact = worker.evaluate_reconcile_incoming_action(
            st_free, here_unroot, synced_esc,
            self_guid='14', health_floor=420, encounter_fn=lambda s, g: True, now_ms=1000,
            cc_wait_elapsed=0.5, cc_wait_budget=8.0, recent_face_rejected=True,
        )
        self.assertEqual(act_contact, 'contact')
        self.assertEqual(det_contact['unit']['guid'], 'b1')

        # 3) Safety invariant: if an elite appears or HP drops below health_floor while stunned -> MUST retreat, not wait!
        st_low = mk_basilisk_state(380, stunned=True, rooted=False)
        act_low, _ = worker.evaluate_reconcile_incoming_action(
            st_low, here_pre, escape,
            self_guid='14', health_floor=420, encounter_fn=lambda s, g: True, now_ms=1000,
            cc_wait_elapsed=1.0, cc_wait_budget=8.0, recent_face_rejected=True,
        )
        self.assertEqual(act_low, 'retreat')

        st_elite = mk_basilisk_state(1939, stunned=True, rooted=False, mobs=[('e1', 5419, 42, 5000, 1)])
        act_el, _ = worker.evaluate_reconcile_incoming_action(
            st_elite, here_pre, escape,
            self_guid='14', health_floor=420, encounter_fn=lambda s, g: True, now_ms=1000,
            cc_wait_elapsed=1.0, cc_wait_budget=8.0, recent_face_rejected=True,
        )
        self.assertEqual(act_el, 'retreat')

    def test_stand_and_fight_slowed_latch_persists_across_slow_expiry_and_resets_on_ooc_or_elite_overlevel(self):
        orig_cfg = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig_cfg)
        worker.configure('fixture_slow_latch', ROOT / 'data/stages/43_46_tanaris_manual.json', char_guid='14')

        here = [-8379.77, -4260.91, 12.34]
        escape = {'origin': list(here), 'points': [dict(zip('xyz', here)), {'x': -8350.0, 'y': -4260.0, 'z': 11.2}]}
        proof = types.SimpleNamespace(terminal='alive', recovery_required=False, reasons=())

        def mk_state(self_hp, mobs, *, run_speed=7.0, rooted=False, in_combat=True, ghost=False):
            vis = []
            evs = []
            for idx, (guid, entry, lv, hp, rank) in enumerate(mobs, 1):
                vis.append({
                    'guid': guid, 'type_id': 3, 'entry': entry, 'level': lv, 'rank': rank,
                    'health': hp, 'max_health': 2310, 'health_transmitted': True,
                    'in_combat': in_combat, 'target_guid': '14' if in_combat else None,
                    'movement': {'position_xyzo': [here[0] + 2.5, here[1], here[2], 0.0]},
                })
                if in_combat:
                    evs.append({'sequence': idx, 'kind': 'attack_start', 'attack': {'attacker_guid': guid, 'target_guid': '14'}})
            return {
                'self': {
                    'guid': '14', 'level': 43, 'health': self_hp, 'max_health': 2131,
                    'in_combat': in_combat, 'ghost': ghost, 'run_speed': run_speed, 'rooted': rooted,
                },
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': vis,
                'event_log': evs,
            }

        # 1) r1_s1 replay: slow triggers stand-and-fight vs 3 ordinary mobs, then slow expires 0.94s later (run_speed=7.0).
        # With latch=True, evaluate_refresh_guard MUST NOT retreat with refresh_multi_attacker_retreat!
        three_ord = [('m1', 5420, 46, 533, 0), ('m2', 5426, 44, 1800, 0), ('m3', 5423, 44, 1900, 0)]
        st_r1_slow = mk_state(1340, three_ord, run_speed=3.5)
        latched_events = []
        stopped_r1_1, _ = worker.evaluate_refresh_guard(
            st_r1_slow, 'm1', proof, 1000, 9999.0, 100.0, 760, True, lambda s, g: False, 2885,
            on_stand_and_fight=latched_events.append, latched_stand_and_fight=False,
        )
        self.assertIsNone(stopped_r1_1)
        self.assertEqual(len(latched_events), 1)

        st_r1_clear = mk_state(1340, three_ord, run_speed=7.0, rooted=False)
        stopped_r1_2, _ = worker.evaluate_refresh_guard(
            st_r1_clear, 'm1', proof, 1940, 9999.0, 101.0, 760, True, lambda s, g: False, 2905,
            latched_stand_and_fight=True,
        )
        self.assertIsNone(stopped_r1_2)

        # 2) r2_s1 replay: 2 Lv44 Scorpid Tail Lashers; rooted/dazed at low HP triggers latch, then 0.5s later Daze clears at HP=356 <= 426.
        two_lashers = [('s1', 5423, 44, 1192, 0), ('s2', 5423, 44, 2139, 0)]
        st_r2_root = mk_state(410, two_lashers, run_speed=7.0, rooted=True)
        low_events = []
        stopped_r2_1, _ = worker.evaluate_refresh_guard(
            st_r2_root, 's1', proof, 2000, 9999.0, 200.0, 760, True, lambda s, g: True, 4700,
            on_stand_and_fight=low_events.append, latched_stand_and_fight=False,
        )
        self.assertIsNone(stopped_r2_1)
        self.assertTrue(any(e.get('trigger') == 'low_health' for e in low_events))

        st_r2_clear = mk_state(356, two_lashers, run_speed=7.0, rooted=False)
        stopped_r2_2, _ = worker.evaluate_refresh_guard(
            st_r2_clear, 's1', proof, 2500, 9999.0, 200.5, 760, True, lambda s, g: True, 4766,
            latched_stand_and_fight=True,
        )
        self.assertIsNone(stopped_r2_2)

        # Handoff / recovery / post-kill also respect the latch even when slow has temporarily expired.
        self.assertEqual(
            worker.classify_non_dead_post_fight(
                st_r2_clear, self_guid='14', progression=True, healthy=False,
                add_trial=True, engage_on_contact=True, encounter_fn=lambda s, g: False,
                latched_stand_and_fight=True,
            ),
            'combat_handoff',
        )
        dec_rec, det_rec = worker.evaluate_recovery_incoming(
            st_r2_clear, here, escape, 760, lambda s, g: False, 2500,
            allow_outside_bounds=True, latched_stand_and_fight=True,
        )
        self.assertEqual((dec_rec, det_rec['reason']), ('engage', 'stand_and_fight_slowed'))
        self.assertTrue(det_rec.get('latched'))
        act_rec, _ = worker.evaluate_reconcile_incoming_action(
            st_r2_clear, here, escape, self_guid='14', health_floor=760,
            encounter_fn=lambda s, g: False, now_ms=2500, allow_outside_bounds=True,
            latched_stand_and_fight=True,
        )
        self.assertEqual(act_rec, 'contact')
        self.assertEqual(
            worker.should_handoff_post_kill_attacker(
                st_r2_clear, self_guid='14', encounter_fn=lambda s, g: False, base_floor=760,
                latched_stand_and_fight=True,
            ),
            (True, True),
        )

        # 3) Safety release: elite or over-level (> 43 + 4 = 48) MUST break latch and allow retreat; OOC resets latch!
        st_elite = mk_state(1200, [('m1', 5423, 44, 1500, 0), ('e1', 5423, 44, 5000, 1)], run_speed=7.0)
        self.assertTrue(worker.should_reset_stand_and_fight_latch(st_elite, self_guid='14'))
        stopped_el, _ = worker.evaluate_refresh_guard(
            st_elite, 'm1', proof, 3000, 9999.0, 201.0, 760, True, lambda s, g: False, 4800,
            latched_stand_and_fight=True,
        )
        self.assertIsNotNone(stopped_el)
        self.assertEqual(stopped_el[0], 'refresh_multi_attacker_retreat')

        st_over = mk_state(1200, [('m1', 5423, 48, 2500, 0), ('m2', 5423, 44, 1500, 0)], run_speed=7.0)
        self.assertTrue(worker.should_reset_stand_and_fight_latch(st_over, self_guid='14'))
        stopped_ov, _ = worker.evaluate_refresh_guard(
            st_over, 'm1', proof, 3000, 9999.0, 201.0, 760, True, lambda s, g: False, 4801,
            latched_stand_and_fight=True,
        )
        self.assertIsNotNone(stopped_ov)
        self.assertEqual(stopped_ov[0], 'refresh_multi_attacker_retreat')

        # Still latched during active ordinary combat, cleared once OOC or dead
        self.assertFalse(worker.should_reset_stand_and_fight_latch(st_r2_clear, self_guid='14'))
        st_ooc = mk_state(900, [], run_speed=7.0, in_combat=False)
        self.assertTrue(worker.should_reset_stand_and_fight_latch(st_ooc, self_guid='14'))

    def test_mid_retreat_daze_or_slow_triggers_stand_and_fight_turnaround_in_field_leash(self):
        orig_cfg = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig_cfg)
        worker.configure('fixture_retreat_slow_turn', ROOT / 'data/stages/43_46_tanaris_manual.json', char_guid='14')

        p0 = [-8061.5, -4056.374, 9.49135]
        p1 = [-8041.5, -4056.374, 9.49135]
        anchor = [-7168.0, -3778.0, 8.46135]
        pos = list(p0)
        esc_box = {
            'esc': {
                'origin': list(p0),
                'safe_anchor': list(anchor),
                'points': [{'x': p0[0], 'y': p0[1], 'z': p0[2]}, {'x': p1[0], 'y': p1[1], 'z': p1[2]}, {'x': anchor[0], 'y': anchor[1], 'z': anchor[2]}],
            }
        }
        drains = {'n': 0}

        def mk_retreat_state(run_speed, mobs, cur_pos):
            vis = [
                {
                    'guid': g, 'type_id': 3, 'entry': ent, 'level': lv, 'rank': rk,
                    'health': hp, 'max_health': 2200, 'health_transmitted': True,
                    'in_combat': True, 'target_guid': '14',
                    'movement': {'position_xyzo': [cur_pos[0] - 4.0, cur_pos[1], cur_pos[2], 0.0]},
                }
                for g, ent, lv, hp, rk in mobs
            ]
            evs = [{'sequence': i, 'kind': 'attack_start', 'attack': {'attacker_guid': g, 'target_guid': '14'}} for i, (g, *_) in enumerate(mobs, 1)]
            return {
                'self': {
                    'guid': '14', 'level': 43, 'health': 1200, 'max_health': 2131,
                    'in_combat': True, 'ghost': False, 'run_speed': run_speed, 'rooted': False,
                },
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': vis,
                'event_log': evs,
            }

        three_ord = [('m1', 5420, 45, 1900, 0), ('m2', 5420, 46, 2200, 0), ('m3', 5429, 43, 1600, 0)]

        def drain_fn():
            drains['n'] += 1
            # First drain (before chunk 0): normal 7.0 speed -> retreat starts.
            # Second drain (after chunk 0): hit with 1604 Dazed (run_speed=3.5) -> must turn around and latch!
            spd = 7.0 if drains['n'] <= 1 else 3.5
            return mk_retreat_state(spd, three_ord, pos)

        def rpc_fn(method, params):
            if method == 'bridge.follow_path':
                end = params['points'][-1]
                return {'result': {'submittedPosition': [end['x'], end['y'], end['z'], 0.0]}}
            return {'result': {}}

        latched_flag = {'v': False}

        def handoff_fn(st_h, cur_h):
            det = worker.retreat_slowed_stand_and_fight_handoff(
                st_h, cur_h, esc_box['esc'], self_guid='14', now_ms=1000, latched=latched_flag['v'],
            )
            if det is not None:
                latched_flag['v'] = True
            return det

        now_c = {'t': 100.0}
        resumed, rec = worker.execute_field_leash_retreat_and_resume(
            reason='combat_recovery_retreat',
            kills_so_far=0,
            anchor=anchor,
            self_guid='14',
            hostile={5420, 5429},
            deadline=500.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos,
            set_pos=lambda land: pos.__setitem__(slice(None), list(land[:3])),
            get_escape=lambda: esc_box['esc'],
            set_escape=lambda e: esc_box.__setitem__('esc', e),
            drain_fn=drain_fn,
            rpc_fn=rpc_fn,
            stream_now_fn=lambda: 1000.0,
            wait_recovery_fn=lambda *a, **kw: ('ready', {}),
            return_to_bounds_fn=lambda: (True, {}),
            inside_fn=lambda pt: True,
            incoming_handoff_fn=handoff_fn,
            clock=lambda: now_c['t'],
            wall_clock=lambda: 1798580000.0,
            sleep=lambda s: now_c.__setitem__('t', now_c['t'] + s),
        )
        self.assertTrue(resumed)
        self.assertEqual(rec['status'], 'resumed_incoming_engage')
        self.assertEqual(rec['chunks_retreated'], 1)
        self.assertTrue(latched_flag['v'])
        self.assertEqual(rec['retreat_incoming']['reason'], 'stand_and_fight_slowed')
        self.assertEqual(rec['retreat_incoming']['slow_reason'], 'run_speed_slowed')

        # Elite attacker mid-retreat while slowed MUST NOT turn around (retreat continues!)
        st_elite_slow = mk_retreat_state(3.5, [('m1', 5420, 45, 1900, 0), ('e1', 5420, 45, 5000, 1)], pos)
        self.assertIsNone(
            worker.retreat_slowed_stand_and_fight_handoff(
                st_elite_slow, pos, esc_box['esc'], self_guid='14', now_ms=1000, latched=True,
            )
        )


if __name__ == '__main__':
    unittest.main()
