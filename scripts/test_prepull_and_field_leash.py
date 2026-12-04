"""Unit tests for pre-pull hesitation fixes, configurable counterattack, and field leash resume."""
import json
import math
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

if not shutil.which('ip'):
    raise unittest.SkipTest('worker/session tests require WSL environment')

import agent_wow_rectangle_worker as worker
import agent_wow_session as session
from agent_wow_attackers import bounded_encounter
from agent_wow_field_guard import assess
from agent_wow_neighbor_policy import evaluate


class PrePullAndCheckpointTests(unittest.TestCase):
    def test_drain_checkpoint_throttled_and_flushed_on_error_and_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            b = object.__new__(session.PureNetworkBackend)
            b.run_id = 'test_cp'
            b.self_guid = '9'
            b.session_id = 'sess1'
            b.packets = []
            b.cursor = 0
            b.incremental = None
            b.incremental_cursor = 0
            b.state = None
            b.session = None
            b.position_context = session.PositionContext()
            b.connection_evidence = session.ConnectionEvidence()
            b.session_start_position = None
            b.observed_position = None
            b._sample_wall = 0.0
            b.checkpoint_interval_seconds = 5.0
            b._last_checkpoint_wall = None
            b._checkpoint_cursor = -1
            b.checkpoint_path = tmp_dir / 'cp.packets.json'
            b.trace_path = tmp_dir / 'trace.packets.json'

            writes = []
            orig_write = Path.write_text

            def tracking_write(path_self, data, *args, **kwargs):
                if path_self == b.checkpoint_path:
                    writes.append(len(json.loads(data)['packets']))
                return orig_write(path_self, data, *args, **kwargs)

            seq = [0]

            def fake_rpc(method, params):
                assert method == 'bridge.poll'
                seq[0] += 1
                return {
                    'result': {
                        'sessionId': 'sess1',
                        'lastSequence': seq[0],
                        'packets': [{
                            'sequence': seq[0],
                            'monotonicMs': seq[0] * 100,
                            'opcode': 0x999,
                            'payload': '',
                        }],
                    }
                }

            class FakeInc:
                def apply(self, pkts):
                    return {
                        'session_id': 'sess1',
                        'errors': [],
                        'login': {'map': 0, 'position_xyzo': [0, 0, 0, 0]},
                        'self': {'movement': {'position_xyzo': [0, 0, 0, 0]}},
                        'visible_objects': [],
                        'event_log': [],
                    }

            b.rpc = fake_rpc
            b.incremental = FakeInc()
            fake_now = [100.0]

            with patch.object(Path, 'write_text', tracking_write), \
                 patch('agent_wow_session.time.monotonic', side_effect=lambda: fake_now[0]), \
                 patch('agent_wow_session.session_process_evidence', return_value={'alive': True}):
                # First drain writes checkpoint immediately.
                b.drain()
                self.assertEqual(writes, [1])
                # Rapid drains within 5.0s do NOT write checkpoint again.
                fake_now[0] = 101.0
                b.drain()
                fake_now[0] = 104.5
                b.drain()
                self.assertEqual(writes, [1])
                # After interval elapses (>= 5.0s), checkpoint writes again.
                fake_now[0] = 105.5
                b.drain()
                self.assertEqual(writes, [1, 4])
                # Immediate drain within next window skipped, then error force-flushes.
                fake_now[0] = 106.0
                b.drain()
                self.assertEqual(writes, [1, 4])

                def fail_rpc(method, params):
                    return {'error': {'message': 'boom'}}

                b.rpc = fail_rpc
                with self.assertRaises(RuntimeError):
                    b.drain()
                self.assertEqual(writes, [1, 4, 5])

                # _write_trace also force-flushes checkpoint.
                b.packets.append({'sequence': 6, 'monotonic_ms': 600, 'opcode': 0x999, 'payload_base64': ''})
                b.cursor = 6
                b._write_trace(capture_complete=True)
                self.assertEqual(writes, [1, 4, 5, 6])
                self.assertTrue(b.trace_path.is_file())

    def test_target_engage_min_ratio_aligned_with_search_hp_and_configurable(self):
        old_p = dict(worker.P)
        try:
            worker.P.clear()
            worker.P.update(engage_on_contact_trial=True)
            # Default search_hp_ratio is 0.75; no sudden jump to 0.90 for near/higher level mobs.
            self.assertEqual(worker.search_hp_ratio(), 0.75)
            self.assertEqual(worker.target_engage_min_ratio(33, 33), 0.75)
            self.assertEqual(worker.target_engage_min_ratio(33, 35), 0.75)
            self.assertEqual(worker.target_engage_min_ratio(33, 30), 0.75)
            # Explicit search_hp_ratio propagates cleanly.
            worker.P['search_hp_ratio'] = 0.80
            self.assertEqual(worker.target_engage_min_ratio(33, 35), 0.80)
            # Explicit pre_pull_hp_ratio overrides search_hp_ratio.
            worker.P['pre_pull_hp_ratio'] = 0.85
            self.assertEqual(worker.target_engage_min_ratio(33, 35), 0.85)
        finally:
            worker.P.clear()
            worker.P.update(old_p)

    def test_incoming_contact_status_fights_directly_ignoring_distant_exit_risks(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_inc_direct', ROOT / 'data/stages/33_35_stv_gromgol_east.json', char_guid='9')
        here = [-12010.0, 100.0, 15.0]
        anchor = [-12357.88281, 155.56027, 4.30149]
        # Escape path passes near a distant unrelated mob 55yd away.
        escape = {
            'origin': list(here),
            'points': [
                {'x': -12010.0, 'y': 100.0, 'z': 15.0},
                {'x': -12065.0, 'y': 100.0, 'z': 15.0},
                {'x': anchor[0], 'y': anchor[1], 'z': anchor[2]},
            ],
            'safe_anchor': anchor,
        }
        attacker = {
            'guid': 'mob_atk', 'type_id': 3, 'entry': 99999, 'rank': 0, 'level': 35,
            'health': 1000, 'max_health': 1000,
            'movement': {'position_xyzo': [-12012.5, 100.0, 15.0, 0.0]},
        }
        distant_bystander = {
            'guid': 'mob_far', 'type_id': 3, 'entry': 1108, 'rank': 0, 'level': 34,
            'health': 900, 'max_health': 900,
            'movement': {'position_xyzo': [-12065.0, 102.0, 15.0, 0.0]},
        }
        state = {
            'self': {'guid': '9', 'level': 33, 'health': 1100, 'max_health': 1600, 'ghost': False, 'in_combat': True},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [attacker, distant_bystander],
            'event_log': [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'mob_atk', 'target_guid': '9'}}],
        }
        # 1100/1600 = 68.75% >= 65% (+2 ratio), non-whitelist +2 attacker at 2.5yd, distant mob 55yd away on exit path -> 'contact'!
        status, ev = worker.incoming_contact_status(state, here, attacker, {'mob_atk'}, escape, {1108, 99999}, 1000.0, anchor)
        self.assertEqual(status, 'contact')
        self.assertAlmostEqual(ev['distance'], 2.5, places=2)

        # Elite or +3 mob is still rejected.
        elite = dict(attacker, rank=1)
        status_e, _ = worker.incoming_contact_status(state, here, elite, {'mob_atk'}, escape, {1108, 99999}, 1000.0, anchor)
        self.assertEqual(status_e, 'incoming target ineligible')
        plus3 = dict(attacker, level=36)
        status_p3, _ = worker.incoming_contact_status(state, here, plus3, {'mob_atk'}, escape, {1108, 99999}, 1000.0, anchor)
        self.assertEqual(status_p3, 'incoming target ineligible')


class ConfigurableCounterattackAndPatrolTests(unittest.TestCase):
    def _mk_state(self, self_lv, self_hp, max_hp, mobs, *, in_combat=True):
        vis = []
        evs = []
        for i, m in enumerate(mobs, 1):
            vis.append({
                'guid': m['guid'], 'type_id': 3, 'entry': m.get('entry', 99999),
                'rank': m.get('rank', 0), 'level': m['level'],
                'health': m.get('health', 900), 'max_health': m.get('max_health', 900),
                'health_transmitted': True,
                'movement': {'position_xyzo': list(m.get('pos', [-12010.0, 100.0, 15.0])) + [0.0]},
            })
            if m.get('attacking', True):
                evs.append({'sequence': i, 'kind': 'attack_start', 'attack': {'attacker_guid': m['guid'], 'target_guid': '9'}})
        return {
            'self': {'guid': '9', 'level': self_lv, 'health': self_hp, 'max_health': max_hp, 'ghost': False, 'in_combat': in_combat},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': vis,
            'event_log': evs,
        }

    def test_configurable_max_defend_delta_and_max_attackers(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_cfg', ROOT / 'data/stages/33_35_stv_gromgol_east.json', char_guid='9')
        here = [-12010.0, 100.0, 15.0]
        escape = {'origin': list(here), 'points': [list(here)]}
        proof = types.SimpleNamespace(terminal='alive', recovery_required=False, reasons=())

        # Default (max_defend_level_delta=2, max_simultaneous_attackers=2):
        # 2 non-whitelist +2 ordinary mobs -> allowed in bounded_encounter, recovery_incoming, refresh_guard.
        st_2_plus2 = self._mk_state(33, 1200, 1600, [
            {'guid': 'm1', 'level': 35, 'entry': 88888, 'health': 1000, 'max_health': 1000},
            {'guid': 'm2', 'level': 35, 'entry': 88889, 'health': 1000, 'max_health': 1000},
        ])
        self.assertTrue(bounded_encounter(st_2_plus2, '9', 'm1'))
        dec, det = worker.evaluate_recovery_incoming(
            st_2_plus2, here, escape, 340, lambda s, g: bounded_encounter(s, '9', g), 0
        )
        self.assertEqual(dec, 'engage')
        self.assertEqual(det['reason'], 'healthy_two_ordinary_attackers')
        stopped, _ = worker.evaluate_refresh_guard(
            st_2_plus2, 'm1', proof, 0, 999.0, 10.0, 340, True, lambda s, g: bounded_encounter(s, '9', g), 10
        )
        self.assertIsNone(stopped)

        # 3rd mob, elite, or +3 mob -> rejected!
        st_3 = self._mk_state(33, 1500, 1600, [
            {'guid': 'm1', 'level': 33}, {'guid': 'm2', 'level': 33}, {'guid': 'm3', 'level': 33},
        ])
        self.assertFalse(bounded_encounter(st_3, '9', 'm1'))
        stopped_3, _ = worker.evaluate_refresh_guard(st_3, 'm1', proof, 0, 999.0, 10.0, 340, True, lambda s, g: bounded_encounter(s, '9', g), 10)
        self.assertEqual(stopped_3[0], 'refresh_multi_attacker_retreat')

        st_elite = self._mk_state(33, 1500, 1600, [
            {'guid': 'm1', 'level': 33}, {'guid': 'm2', 'level': 33, 'rank': 1},
        ])
        self.assertFalse(bounded_encounter(st_elite, '9', 'm1'))
        stopped_e, _ = worker.evaluate_refresh_guard(st_elite, 'm1', proof, 0, 999.0, 10.0, 340, True, lambda s, g: bounded_encounter(s, '9', g), 10)
        self.assertEqual(stopped_e[0], 'refresh_multi_attacker_retreat')

        st_plus3 = self._mk_state(33, 1500, 1600, [
            {'guid': 'm1', 'level': 33}, {'guid': 'm2', 'level': 36},
        ])
        self.assertFalse(bounded_encounter(st_plus3, '9', 'm1'))
        stopped_p3, _ = worker.evaluate_refresh_guard(st_plus3, 'm1', proof, 0, 999.0, 10.0, 340, True, lambda s, g: bounded_encounter(s, '9', g), 10)
        self.assertEqual(stopped_p3[0], 'refresh_multi_attacker_retreat')

        # Custom override: max_defend_level_delta=1, max_simultaneous_attackers=1 -> rejects +2 and 2nd attacker!
        worker.P['max_defend_level_delta'] = 1
        worker.P['max_simultaneous_attackers'] = 1
        self.assertFalse(bounded_encounter(st_2_plus2, '9', 'm1', max_level_delta=1, max_attackers=1))
        self.assertIsNone(worker.single_attacker_engage_min_ratio(33, 35))
        dec_cfg, _ = worker.evaluate_recovery_incoming(
            st_2_plus2, here, escape, 340,
            lambda s, g: bounded_encounter(s, '9', g, max_level_delta=1, max_attackers=1), 0
        )
        self.assertEqual(dec_cfg, 'retreat')
        stopped_cfg, _ = worker.evaluate_refresh_guard(
            st_2_plus2, 'm1', proof, 0, 999.0, 10.0, 340, True,
            lambda s, g: bounded_encounter(s, '9', g, max_level_delta=1, max_attackers=1), 10
        )
        self.assertEqual(stopped_cfg[0], 'refresh_multi_attacker_retreat')

    def test_single_attacker_engage_ratios_covers_plus2_and_custom_map(self):
        old_p = dict(worker.P)
        try:
            worker.P.clear()
            self.assertEqual(worker.single_attacker_engage_min_ratio(33, 30), 0.45)
            self.assertEqual(worker.single_attacker_engage_min_ratio(33, 31), 0.45)
            self.assertEqual(worker.single_attacker_engage_min_ratio(33, 32), 0.50)
            self.assertEqual(worker.single_attacker_engage_min_ratio(33, 33), 0.55)
            self.assertEqual(worker.single_attacker_engage_min_ratio(33, 34), 0.60)
            self.assertEqual(worker.single_attacker_engage_min_ratio(33, 35), 0.65)
            self.assertIsNone(worker.single_attacker_engage_min_ratio(33, 36))
            worker.P['single_attacker_engage_ratios'] = {'2': 0.72}
            self.assertEqual(worker.single_attacker_engage_min_ratio(33, 35), 0.72)
        finally:
            worker.P.clear()
            worker.P.update(old_p)

    def test_non_whitelist_pass_through_and_no_false_unsafe_hold(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_pass', ROOT / 'data/stages/33_35_stv_gromgol_east.json', char_guid='9')
        here = [-12010.0, 100.0, 15.0]
        dest = {'x': -11990.0, 'y': 100.0, 'z': 15.0}
        low_non_wl = {
            'guid': 'low_mob', 'type_id': 3, 'entry': 77777, 'rank': 0, 'level': 30,
            'health': 700, 'max_health': 700,
            'movement': {'position_xyzo': [-12000.0, 103.0, 15.0, 0.0]},
        }
        danger_elite = {
            'guid': 'elite_mob', 'type_id': 3, 'entry': 77778, 'rank': 1, 'level': 33,
            'health': 3000, 'max_health': 3000,
            'movement': {'position_xyzo': [-12000.0, 125.0, 15.0, 0.0]},
        }
        st_low = {
            'self': {'guid': '9', 'level': 33, 'health': 1600, 'max_health': 1600, 'ghost': False, 'in_combat': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [low_non_wl],
            'event_log': [],
        }
        # Default assess blocks low_non_wl (within 18-3+3=18yd); allow_pass_fightable=True lets patrol walk right through!
        r_strict = assess(st_low, here, [dest], None, {77777, 77778}, 0.0, set(), max_level_delta=2, max_defend_level_delta=2, allow_pass_fightable=False)
        self.assertTrue(r_strict[0]['blocked'])
        self.assertTrue(r_strict[0]['fightable'])
        self.assertFalse(r_strict[0]['high_danger'])
        r_pass = assess(st_low, here, [dest], None, {77777, 77778}, 0.0, set(), max_level_delta=2, max_defend_level_delta=2, allow_pass_fightable=True)
        self.assertFalse(r_pass[0]['blocked'])

        # Elite within 35yd stays blocked even with allow_pass_fightable=True!
        st_elite = dict(st_low, visible_objects=[low_non_wl, danger_elite])
        r_elite_pass = {r['guid']: r for r in assess(st_elite, here, [dest], None, {77777, 77778}, 0.0, set(), max_level_delta=2, max_defend_level_delta=2, allow_pass_fightable=True)}
        self.assertFalse(r_elite_pass['low_mob']['blocked'])
        self.assertTrue(r_elite_pass['elite_mob']['blocked'])
        self.assertTrue(r_elite_pass['elite_mob']['high_danger'])

        # Neighbor policy: non-whitelist +2 ordinary mob uses real 18+2+3=23yd aggro (not 30yd panic).
        plus2_non_wl = {
            'guid': 'p2_mob', 'type_id': 3, 'entry': 77779, 'rank': 0, 'level': 35,
            'health': 1000, 'max_health': 1000,
            'movement': {'position_xyzo': [-11985.0, 100.0, 15.0, 0.0]},  # 25yd away
        }
        recs = {r['neighbor']: r for r in evaluate(
            {'self': {'level': 33}, 'visible_objects': [plus2_non_wl]},
            {'guid': 'tgt', 'entry': 1108, 'position': [-12012.0, 100.0, 15.0]},
            here, 0.0, {1108: {'faction': 14, 'rank': 0}, 77779: {'faction': 16, 'rank': 0}},
            set(), True, max_defend_level_delta=2,
        )}
        self.assertFalse(recs['p2_mob']['blocked'])

        # patrol_hold safety: low non-whitelist mob nearby -> NOT unsafe hold!
        escape = {'origin': list(here), 'points': [dict(zip(('x', 'y', 'z'), here))]}
        def assess_fn(s, h, ps, tgt=None, *, allow_pass_fightable=False):
            return not any(r['blocked'] for r in assess(s, h, ps, tgt, {77777, 77778}, 0.0, set(), max_level_delta=2, max_defend_level_delta=2, allow_pass_fightable=allow_pass_fightable))
        act_low, safe_low, _ = worker.evaluate_patrol_hold_safety(
            st_low, here, escape, assess_path_fn=assess_fn, scan_fn=lambda s, h: [], healthy_search_fn=lambda s: True,
        )
        self.assertEqual((act_low, safe_low), ('fightable_blocker_pass_through', True))
        # High-danger elite nearby -> triggers unsafe_hold!
        act_el, safe_el, _ = worker.evaluate_patrol_hold_safety(
            st_elite, here, escape, assess_path_fn=assess_fn, scan_fn=lambda s, h: [], healthy_search_fn=lambda s: True,
        )
        self.assertEqual((act_el, safe_el), ('unsafe_hold', False))


class OutOfBoundsAndFieldLeashTests(unittest.TestCase):
    def test_target_drifting_outside_bounds_does_not_abort_and_returns_to_bounds(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_oob', ROOT / 'data/stages/33_35_stv_gromgol_east.json', char_guid='9')
        worker.P['_active_bounds_rects'] = [list(worker.P['bounds'])]
        # Bounds X=[-12077, -11950], Y=[-105, 251]; mob drifts 0.85yd west of X=-12077 -> -12077.85!
        oob_gorilla = {
            'guid': 'g1', 'type_id': 3, 'entry': 1108, 'rank': 0, 'level': 33,
            'health': 400, 'max_health': 900, 'health_transmitted': True,
            'movement': {'position_xyzo': [-12077.85, 50.0, 15.0, 0.0]},
        }
        state = {
            'self': {'guid': '9', 'level': 33, 'health': 1200, 'max_health': 1600, 'ghost': False, 'in_combat': True},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [oob_gorilla],
            'event_log': [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'g1', 'target_guid': '9'}}],
        }
        proof = types.SimpleNamespace(terminal='alive', recovery_required=False, reasons=())
        stopped, _ = worker.evaluate_refresh_guard(
            state, 'g1', proof, 0.0, 999.0, 10.0, 340, True, lambda s, g: True, 10,
        )
        self.assertIsNone(stopped)

        # Elite outside bounds still aborts.
        oob_elite = dict(oob_gorilla, rank=1)
        state_el = dict(state, visible_objects=[oob_elite])
        stopped_el, _ = worker.evaluate_refresh_guard(
            state_el, 'g1', proof, 0.0, 999.0, 10.0, 340, True, lambda s, g: True, 10,
        )
        self.assertIsNotNone(stopped_el)
        self.assertEqual(stopped_el[0], 'refresh_target_outside_bounds')

        # Post-combat return_inside_bounds walks back inside bounds without retreating to camp.
        pos = [[-12080.0, 50.0, 15.0]]
        moves = []

        def surface_fn(a, b):
            return [{'x': a[0], 'y': a[1], 'z': a[2]}, {'x': b[0], 'y': b[1], 'z': b[2]}]

        def move_fn(ps, phase, allow_pass_fightable=False):
            moves.append((phase, allow_pass_fightable, ps[-1]))
            pos[0] = [ps[-1]['x'], ps[-1]['y'], ps[-1]['z']]
            return True

        ok, rec = worker.return_inside_bounds(
            here=pos[0],
            rects=[worker.P['bounds']],
            inside_fn=worker.inside,
            surface_fn=surface_fn,
            assess_path_fn=lambda s, h, ps, t=None, allow_pass_fightable=False: True,
            move_fn=move_fn,
            drain_fn=lambda: state,
            get_pos=lambda: pos[0],
        )
        self.assertTrue(ok)
        self.assertEqual(rec['status'], 'returned_to_bounds')
        self.assertTrue(worker.inside(pos[0]))
        self.assertEqual(moves[0][0], 'return_to_bounds')

    def test_field_leash_stops_in_place_heals_and_returns_without_running_to_anchor(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_leash', ROOT / 'data/stages/33_35_stv_gromgol_east.json', char_guid='9')
        worker.P['_active_bounds_rects'] = [list(worker.P['bounds'])]
        anchor = [-12357.88281, 155.56027, 4.30149]
        start = [-12060.0, 100.0, 15.0]
        # Build straight escape points from start (-12060) to anchor (-12357.88) in 10yd steps.
        pts = []
        steps = 30
        for i in range(steps + 1):
            frac = i / steps
            pts.append({
                'x': start[0] + (anchor[0] - start[0]) * frac,
                'y': start[1] + (anchor[1] - start[1]) * frac,
                'z': start[2] + (anchor[2] - start[2]) * frac,
            })
        pos = [list(start)]
        escape_box = [{'origin': list(start), 'points': list(pts), 'safe_anchor': list(anchor)}]
        now = [100.0]
        anchor_fallback_called = [0]
        returned_to_bounds = [0]

        def drain_fn():
            # Combat drops once we retreated >= 45yd from start!
            dist_from_start = math.dist(pos[0], start)
            in_combat = dist_from_start < 45.0
            evs = [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'bad1', 'target_guid': '9'}}] if in_combat else []
            return {
                'self': {'guid': '9', 'level': 33, 'health': 500, 'max_health': 1600, 'ghost': False, 'in_combat': in_combat},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [],
                'event_log': evs,
            }

        def rpc_fn(method, params):
            if method == 'bridge.follow_path':
                end_p = params['points'][-1]
                return {'result': {'submittedPosition': [end_p['x'], end_p['y'], end_p['z'], 0.0]}}
            return {'result': {}}

        def wait_rec_fn(limit, *, target_ratio=0.75, allow_incoming=True, allow_outside_bounds=True):
            now[0] += 6.0
            return 'ready', {'health': 1250, 'max_health': 1600}

        def ret_bounds_fn():
            returned_to_bounds[0] += 1
            pos[0] = [-12075.0, 100.0, 15.0]
            return True, {'status': 'returned_to_bounds', 'actual': list(pos[0])}

        resumed, rec = worker.execute_field_leash_retreat_and_resume(
            reason='combat_recovery_retreat',
            kills_so_far=5,
            anchor=anchor,
            self_guid='9',
            hostile={1108},
            deadline=900.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos[0],
            set_pos=lambda land: pos.__setitem__(0, list(land[:3])),
            get_escape=lambda: escape_box[0],
            set_escape=lambda esc: escape_box.__setitem__(0, esc),
            drain_fn=drain_fn,
            rpc_fn=rpc_fn,
            stream_now_fn=lambda: now[0] * 1000.0,
            wait_recovery_fn=wait_rec_fn,
            return_to_bounds_fn=ret_bounds_fn,
            inside_fn=worker.inside,
            fallback_anchor_resume_fn=lambda: (anchor_fallback_called.__setitem__(0, anchor_fallback_called[0] + 1) or True, {'status': 'resumed'}),
            clock=lambda: now[0],
            wall_clock=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
        )
        self.assertTrue(resumed)
        self.assertEqual(rec['status'], 'resumed_in_field')
        self.assertTrue(rec['leashed_in_field'])
        self.assertFalse(rec['reached_anchor'])
        self.assertEqual(anchor_fallback_called[0], 0)
        self.assertGreater(math.dist(rec['leash_position'], anchor), 150.0)
        self.assertEqual(returned_to_bounds[0], 1)
        self.assertTrue(worker.inside(pos[0]))

    def test_field_leash_falls_back_to_anchor_when_combat_persists(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_leash_fb', ROOT / 'data/stages/33_35_stv_gromgol_east.json', char_guid='9')
        anchor = [-12357.88281, 155.56027, 4.30149]
        start = [-12300.0, 155.56027, 4.30149]
        pts = [
            {'x': start[0] + (anchor[0] - start[0]) * (i / 6), 'y': start[1], 'z': start[2]}
            for i in range(7)
        ]
        pos = [list(start)]
        escape_box = [{'origin': list(start), 'points': list(pts), 'safe_anchor': list(anchor)}]
        now = [100.0]
        fallback_calls = [0]

        def drain_always_combat():
            return {
                'self': {'guid': '9', 'level': 33, 'health': 800, 'max_health': 1600, 'ghost': False, 'in_combat': True},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [],
                'event_log': [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'bad1', 'target_guid': '9'}}],
            }

        def rpc_fn(method, params):
            if method == 'bridge.follow_path':
                end_p = params['points'][-1]
                return {'result': {'submittedPosition': [end_p['x'], end_p['y'], end_p['z'], 0.0]}}
            return {'result': {}}

        def fallback_fn():
            fallback_calls[0] += 1
            return True, {'status': 'resumed', 'actual': list(anchor)}

        resumed, rec = worker.execute_field_leash_retreat_and_resume(
            reason='combat_recovery_retreat',
            kills_so_far=5,
            anchor=anchor,
            self_guid='9',
            hostile={1108},
            deadline=900.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos[0],
            set_pos=lambda land: pos.__setitem__(0, list(land[:3])),
            get_escape=lambda: escape_box[0],
            set_escape=lambda esc: escape_box.__setitem__(0, esc),
            drain_fn=drain_always_combat,
            rpc_fn=rpc_fn,
            stream_now_fn=lambda: now[0] * 1000.0,
            wait_recovery_fn=lambda *a, **kw: ('ready', {}),
            return_to_bounds_fn=lambda: (True, {}),
            inside_fn=worker.inside,
            fallback_anchor_resume_fn=fallback_fn,
            clock=lambda: now[0],
            wall_clock=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
        )
        self.assertTrue(resumed)
        self.assertTrue(rec['reached_anchor'])
        self.assertTrue(rec['fallback_to_anchor'])
        self.assertEqual(fallback_calls[0], 1)

    def test_field_leash_reaggro_fightable_and_danger_re_retreat(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_leash_re', ROOT / 'data/stages/33_35_stv_gromgol_east.json', char_guid='9')
        worker.P['_active_bounds_rects'] = [list(worker.P['bounds'])]
        anchor = [-12357.88281, 155.56027, 4.30149]
        start = [-12060.0, 100.0, 15.0]
        pts = [
            {
                'x': start[0] + (anchor[0] - start[0]) * (i / 30),
                'y': start[1] + (anchor[1] - start[1]) * (i / 30),
                'z': start[2] + (anchor[2] - start[2]) * (i / 30),
            }
            for i in range(31)
        ]

        # Case A: Fightable mob ambushes during field healing -> returns resumed_incoming_engage immediately.
        pos = [list(start)]
        esc_box = [{'origin': list(start), 'points': list(pts), 'safe_anchor': list(anchor)}]
        now = [100.0]

        def drain_a():
            in_c = math.dist(pos[0], start) < 25.0
            evs = [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'bad1', 'target_guid': '9'}}] if in_c else []
            return {
                'self': {'guid': '9', 'level': 33, 'health': 1100, 'max_health': 1600, 'ghost': False, 'in_combat': in_c},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [],
                'event_log': evs,
            }

        def rpc_fn(method, params):
            if method == 'bridge.follow_path':
                end_p = params['points'][-1]
                return {'result': {'submittedPosition': [end_p['x'], end_p['y'], end_p['z'], 0.0]}}
            return {'result': {}}

        resumed_a, rec_a = worker.execute_field_leash_retreat_and_resume(
            reason='combat_recovery_retreat', kills_so_far=3, anchor=anchor, self_guid='9', hostile={1108},
            deadline=900.0, stop_requested={'reason': None},
            get_pos=lambda: pos[0], set_pos=lambda land: pos.__setitem__(0, list(land[:3])),
            get_escape=lambda: esc_box[0], set_escape=lambda e: esc_box.__setitem__(0, e),
            drain_fn=drain_a, rpc_fn=rpc_fn, stream_now_fn=lambda: now[0] * 1000.0,
            wait_recovery_fn=lambda *a, **kw: ('incoming_engage', {'reason': 'healthy_single_near_level_attacker'}),
            return_to_bounds_fn=lambda: (True, {}), inside_fn=worker.inside,
            clock=lambda: now[0], wall_clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
        )
        self.assertTrue(resumed_a)
        self.assertEqual(rec_a['status'], 'resumed_incoming_engage')

        # Case B: High-danger mob ambushes during field healing -> continues retreating, re-leashes, heals, returns to bounds!
        pos = [list(start)]
        esc_box = [{'origin': list(start), 'points': list(pts), 'safe_anchor': list(anchor)}]
        now = [100.0]
        rec_calls = [0]

        def wait_rec_b(*a, **kw):
            rec_calls[0] += 1
            if rec_calls[0] == 1:
                return 'incoming_retreat', {'reason': 'attacker_ineligible'}
            return 'ready', {'health': 1300, 'max_health': 1600}

        resumed_b, rec_b = worker.execute_field_leash_retreat_and_resume(
            reason='combat_recovery_retreat', kills_so_far=3, anchor=anchor, self_guid='9', hostile={1108},
            deadline=900.0, stop_requested={'reason': None},
            get_pos=lambda: pos[0], set_pos=lambda land: pos.__setitem__(0, list(land[:3])),
            get_escape=lambda: esc_box[0], set_escape=lambda e: esc_box.__setitem__(0, e),
            drain_fn=drain_a, rpc_fn=rpc_fn, stream_now_fn=lambda: now[0] * 1000.0,
            wait_recovery_fn=wait_rec_b,
            return_to_bounds_fn=lambda: (pos.__setitem__(0, [-12075.0, 100.0, 15.0]) or True, {'status': 'returned_to_bounds'}),
            inside_fn=worker.inside,
            clock=lambda: now[0], wall_clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
        )
        self.assertTrue(resumed_b)
        self.assertEqual(rec_b['status'], 'resumed_in_field')
        self.assertEqual(rec_b['re_retreats'], 1)
        self.assertGreaterEqual(rec_b['chunks_retreated'], 2)
        self.assertFalse(rec_b['reached_anchor'])

    def test_stv_stage_configs_contain_explicit_configurable_parameters(self):
        for rel in (
            'data/stages/33_35_stv_gromgol_east.json',
            'data/stages/33_37_stv_gromgol.json',
            'data/stages/34_37_stv_gromgol_raptors.json',
        ):
            cfg = json.loads((ROOT / rel).read_text(encoding='utf-8'))
            self.assertEqual(cfg['max_target_level_delta'], 2, rel)
            self.assertEqual(cfg['max_defend_level_delta'], 2, rel)
            self.assertEqual(cfg['max_simultaneous_attackers'], 2, rel)
            self.assertEqual(cfg['multi_attacker_floor_ratio'], 0.35, rel)
            self.assertEqual(cfg['multi_attacker_engage_min_ratio'], 0.65, rel)
            self.assertTrue(cfg['field_leash_resume'], rel)


class SoftDeadlineAndConcaveCornerTests(unittest.TestCase):
    def _configure_stv(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_soft_deadline', ROOT / 'data/stages/33_35_stv_gromgol_east.json', char_guid='9')
        worker.P['_active_bounds_rects'] = [
            [-12077.0, -11950.0, -105.0, 251.0],
            [-11950.0, -11815.0, -285.0, 105.0],
        ]

    def test_refresh_guard_finishes_legal_active_combat_past_soft_deadline(self):
        self._configure_stv()
        # Exact s1 incident: lv33 warrior at 89% HP fighting lv32 gorilla at deadline + 0.317s
        gorilla = {
            'guid': 'g1', 'type_id': 3, 'entry': 1108, 'rank': 0, 'level': 32,
            'health': 720, 'max_health': 1100, 'health_transmitted': True,
            'in_combat': True, 'target_guid': '9',
            'movement': {'position_xyzo': [-11970.0, 40.0, 15.0, 0.0]},
        }
        state = {
            'self': {'guid': '9', 'level': 33, 'health': 1621, 'max_health': 1828, 'ghost': False, 'in_combat': True},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [gorilla],
            'event_log': [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'g1', 'target_guid': '9'}}],
        }
        proof = types.SimpleNamespace(terminal='alive', recovery_required=False, reasons=())
        # Past soft deadline by 0.317s -> MUST keep fighting and finish target!
        stopped, _ = worker.evaluate_refresh_guard(
            state, 'g1', proof, 0.0, 1000.0, 1000.317, 340, True, lambda s, g: True, 13291,
        )
        self.assertIsNone(stopped)

        # Past soft deadline by 30s (still within 60s hard grace ceiling) -> still finishes!
        stopped_mid, _ = worker.evaluate_refresh_guard(
            state, 'g1', proof, 0.0, 1000.0, 1030.0, 340, True, lambda s, g: True, 13300,
        )
        self.assertIsNone(stopped_mid)

        # Exceeds hard grace ceiling (deadline + 60s) -> aborts with refresh_deadline_exceeded!
        stopped_hard, _ = worker.evaluate_refresh_guard(
            state, 'g1', proof, 0.0, 1000.0, 1060.5, 340, True, lambda s, g: True, 13350,
        )
        self.assertIsNotNone(stopped_hard)
        self.assertEqual(stopped_hard[0], 'refresh_deadline_exceeded')

        # Genuine danger (low HP <= floor) past deadline -> STILL aborts immediately!
        state_low = dict(state, self=dict(state['self'], health=300))
        stopped_low, _ = worker.evaluate_refresh_guard(
            state_low, 'g1', proof, 0.0, 1000.0, 1001.0, 340, True, lambda s, g: True, 13292,
        )
        self.assertIsNotNone(stopped_low)
        self.assertEqual(stopped_low[0], 'refresh_low_health')

        # Genuine danger (> max_simultaneous_attackers = 3 attackers) past deadline -> STILL retreats!
        g2 = dict(gorilla, guid='g2')
        g3 = dict(gorilla, guid='g3')
        state_3 = dict(
            state,
            visible_objects=[gorilla, g2, g3],
            event_log=[
                {'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'g1', 'target_guid': '9'}},
                {'sequence': 2, 'kind': 'attack_start', 'attack': {'attacker_guid': 'g2', 'target_guid': '9'}},
                {'sequence': 3, 'kind': 'attack_start', 'attack': {'attacker_guid': 'g3', 'target_guid': '9'}},
            ],
        )
        stopped_3, _ = worker.evaluate_refresh_guard(
            state_3, 'g1', proof, 0.0, 1000.0, 1001.0, 340, True, lambda s, g: True, 13293,
        )
        self.assertIsNotNone(stopped_3)
        self.assertEqual(stopped_3[0], 'refresh_multi_attacker_retreat')

        # Not in active combat (out of combat & full HP target) past deadline -> aborts at soft deadline!
        idle_mob = dict(gorilla, health=1100, max_health=1100, in_combat=False, target_guid=None)
        state_idle = dict(
            state,
            self=dict(state['self'], in_combat=False),
            visible_objects=[idle_mob],
            event_log=[],
        )
        stopped_idle, _ = worker.evaluate_refresh_guard(
            state_idle, 'g1', proof, 0.0, 1000.0, 1000.5, 340, True, lambda s, g: True, 13294,
        )
        self.assertIsNotNone(stopped_idle)
        self.assertEqual(stopped_idle[0], 'refresh_deadline_exceeded')

        # Illegal elite target past deadline -> aborts at soft deadline!
        elite_mob = dict(gorilla, rank=1)
        state_elite = dict(state, visible_objects=[elite_mob])
        stopped_el, _ = worker.evaluate_refresh_guard(
            state_elite, 'g1', proof, 0.0, 1000.0, 1000.5, 340, True, lambda s, g: True, 13295,
        )
        self.assertIsNotNone(stopped_el)
        self.assertEqual(stopped_el[0], 'refresh_deadline_exceeded')

    def test_dispatch_guard_blocks_new_pull_past_deadline_but_allows_defending(self):
        self._configure_stv()
        origin = [-11970.0, 40.0, 15.0]
        anchor = [-12357.88281, 155.56027, 4.30149]
        worker.P['engage_on_contact_trial'] = True
        escape = {'origin': list(origin), 'points': [dict(zip(('x', 'y', 'z'), origin)), dict(zip(('x', 'y', 'z'), anchor))]}
        mob = {
            'guid': 'm1', 'type_id': 3, 'entry': 1108, 'rank': 0, 'level': 32,
            'health': 1000, 'max_health': 1000, 'health_transmitted': True,
            'movement': {'position_xyzo': [-11972.0, 40.0, 15.0, 0.0]},
        }
        contact = {'monotonic_ms': 1000.0, 'distance': 2.0, 'target_position': [-11972.0, 40.0, 15.0]}
        st_vol = {
            'self': {'guid': '9', 'level': 33, 'health': 1600, 'max_health': 1828, 'ghost': False, 'in_combat': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [mob],
            'event_log': [],
        }
        # Voluntary pull past deadline -> MUST reject!
        stopped_vol, _ = worker.evaluate_dispatch_guard(
            st_vol, 'm1', 'm1', origin, lambda: 1050.0, 1000.0, 1001.0,
            contact, escape, anchor, {1108}, True, None,
            lambda s, g: True, lambda s, g: True, lambda s, h, m: [], 10,
        )
        self.assertIsNotNone(stopped_vol)
        self.assertEqual(stopped_vol[0], 'dispatch_deadline_exceeded')

        # Active self-defense past soft deadline (within grace) -> allowed!
        st_def = dict(
            st_vol,
            self=dict(st_vol['self'], in_combat=True),
            event_log=[{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'm1', 'target_guid': '9'}}],
        )
        stopped_def, tel_def = worker.evaluate_dispatch_guard(
            st_def, 'm1', 'm1', origin, lambda: 1050.0, 1000.0, 1005.0,
            contact, escape, anchor, {1108}, True, 'bounded_add_trial',
            lambda s, g: True, lambda s, g: True, lambda s, h, m: [], 11,
        )
        self.assertIsNone(stopped_def)
        self.assertIsNotNone(tel_def)

        # Even self-defense aborts once exceeding hard grace ceiling!
        stopped_hard, _ = worker.evaluate_dispatch_guard(
            st_def, 'm1', 'm1', origin, lambda: 1050.0, 1000.0, 1061.0,
            contact, escape, anchor, {1108}, True, 'bounded_add_trial',
            lambda s, g: True, lambda s, g: True, lambda s, h, m: [], 12,
        )
        self.assertIsNotNone(stopped_hard)
        self.assertEqual(stopped_hard[0], 'dispatch_deadline_exceeded')

    def test_should_continue_in_combat_past_soft_stop_helper(self):
        self._configure_stv()
        st_combat = {
            'self': {'guid': '9', 'level': 33, 'health': 1500, 'max_health': 1828, 'ghost': False, 'in_combat': True},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [],
            'event_log': [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'm2', 'target_guid': '9'}}],
        }
        # In combat past soft deadline within grace -> True
        self.assertTrue(worker.should_continue_in_combat_past_soft_stop(
            st_combat, self_guid='9', deadline=1000.0, mono_now=1010.0,
            stop_requested={'reason': None, 'epoch': None}, add_trial=True,
            engage_on_contact=True, encounter_fn=lambda s, g: True,
        ))
        # Out of combat past soft deadline -> False
        st_idle = dict(st_combat, self=dict(st_combat['self'], in_combat=False), event_log=[])
        self.assertFalse(worker.should_continue_in_combat_past_soft_stop(
            st_idle, self_guid='9', deadline=1000.0, mono_now=1010.0,
            stop_requested={'reason': None, 'epoch': None}, add_trial=True,
            engage_on_contact=True, encounter_fn=lambda s, g: True,
        ))
        # Graceful stop_requested while in winnable combat: finishes within grace, stops after grace
        self.assertTrue(worker.should_continue_in_combat_past_soft_stop(
            st_combat, self_guid='9', deadline=2000.0, mono_now=1010.0,
            stop_requested={'reason': 'sigterm', 'epoch': 5000.0}, add_trial=True,
            engage_on_contact=True, encounter_fn=lambda s, g: True, wall_now=5015.0,
        ))
        self.assertFalse(worker.should_continue_in_combat_past_soft_stop(
            st_combat, self_guid='9', deadline=2000.0, mono_now=1010.0,
            stop_requested={'reason': 'sigterm', 'epoch': 5000.0}, add_trial=True,
            engage_on_contact=True, encounter_fn=lambda s, g: True, wall_now=5065.0,
        ))

    def test_find_in_bounds_stepping_stone_resolves_l_shape_concave_corner(self):
        self._configure_stv()
        # Exact Kill #10 L-shape corner: here=(-11955.1, -103.0), target=(-11924.1, -154.6)
        here = [-11955.105, -103.00582, 4.72043]
        target = [-11924.09961, -154.623, 13.19651]
        # Interior stepping stone near the rect1/rect2 overlap seam (x=-11945, y=-90)
        corner_stone = [-11945.0, -90.0, 10.0]
        # Linear interpolation helper
        def lin_surface(a, b):
            return [
                {
                    'x': a[0] + (b[0] - a[0]) * (i / 10),
                    'y': a[1] + (b[1] - a[1]) * (i / 10),
                    'z': a[2] + (b[2] - a[2]) * (i / 10),
                }
                for i in range(11)
            ]
        # Direct path clips concave corner (x<-11950 and y<-105) -> outside bounds!
        direct_ps = lin_surface(here, target)
        self.assertFalse(worker.field_path(here, direct_ps))
        # Stepping stone stays 100% inside composite rects!
        stone, stone_ps = worker.find_in_bounds_stepping_stone(
            here, target, [corner_stone],
            surface_fn=lin_surface, field_path_fn=worker.field_path, min_hop=15.0,
        )
        self.assertEqual(stone, corner_stone)
        self.assertTrue(worker.field_path(here, stone_ps))

    def test_dispatch_guard_skips_camp_trail_exit_risks_when_field_leash_enabled(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_raptor_s2', ROOT / 'data/stages/34_37_stv_gromgol_raptors.json', char_guid='9')
        self.assertTrue(worker.P.get('field_leash_resume'))
        origin = [-12010.0, 145.0, 17.0]
        anchor = [-12357.88281, 155.56027, 4.30149]
        # Escape path back to camp passes near a distant fightable tiger (~60 yd away)
        escape = {
            'origin': list(origin),
            'points': [
                {'x': origin[0], 'y': origin[1], 'z': origin[2]},
                {'x': -12070.0, 'y': 150.0, 'z': 17.0},
                {'x': anchor[0], 'y': anchor[1], 'z': anchor[2]},
            ],
            'safe_anchor': list(anchor),
        }
        target_obj = {
            'guid': 'mob_target', 'type_id': 3, 'entry': 1085, 'level': 35, 'rank': 0,
            'health': 1400, 'max_health': 1400, 'in_combat': False, 'target_guid': None,
            'movement': {'position_xyzo': [-12010.5, 142.3, 17.0, 0.0]},
        }
        distant_tiger = {
            'guid': 'mob_far', 'type_id': 3, 'entry': 1085, 'level': 35, 'rank': 0,
            'health': 1400, 'max_health': 1400, 'in_combat': False, 'target_guid': None,
            'movement': {'position_xyzo': [-12070.0, 150.0, 17.0, 0.0]},
        }
        state = {
            'self': {'level': 35, 'health': 1909, 'max_health': 1909, 'in_combat': False, 'ghost': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [target_obj, distant_tiger],
            'event_log': [],
        }
        contact = {
            'target_guid': 'mob_target',
            'monotonic_ms': 1000.0,
            'distance': 2.8,
            'target_position': [-12010.5, 142.3, 17.0],
        }
        stopped, tel = worker.evaluate_dispatch_guard(
            state, 'mob_target', 'mob_target', origin, lambda: 1050.0,
            200.0, 100.0, contact, escape, anchor, {686, 1085}, True, None,
            lambda s, g: True, lambda s, g: False, lambda *a: [], 10,
        )
        self.assertIsNone(stopped)
        self.assertIsNotNone(tel)
        self.assertEqual(tel['exit_risks_ms'], 0.0)
        # Disabling field_leash_resume restores the legacy camp-trail exit_live_risk veto
        worker.P['field_leash_resume'] = False
        stopped_legacy, _ = worker.evaluate_dispatch_guard(
            state, 'mob_target', 'mob_target', origin, lambda: 1050.0,
            200.0, 100.0, contact, escape, anchor, {686, 1085}, True, None,
            lambda s, g: True, lambda s, g: False, lambda *a: [], 10,
        )
        self.assertIsNotNone(stopped_legacy)
        self.assertEqual(stopped_legacy[0], 'exit_live_risk_at_dispatch')

    def test_classify_non_dead_post_fight_never_breaks_to_camp_while_aggroed(self):
        # Case 1 (exact s1/s2 race): in_combat still False, but mob already targeting us
        st_precombat_aggro = {
            'self': {'level': 35, 'health': 1909, 'max_health': 1909, 'in_combat': False, 'ghost': False},
            'visible_objects': [
                {'guid': 'mob1', 'type_id': 3, 'entry': 1085, 'level': 35, 'rank': 0, 'health': 1400},
            ],
            'event_log': [
                {'kind': 'attack_start', 'attack': {'attacker_guid': 'mob1', 'target_guid': '9'}},
            ],
        }
        self.assertEqual(
            worker.classify_non_dead_post_fight(
                st_precombat_aggro, self_guid='9', progression=True, healthy=False,
                add_trial=True, engage_on_contact=True, encounter_fn=lambda s, g: True,
            ),
            'pre_combat_attacker_handoff',
        )
        # Case 2: pre-combat aggro with ineligible pack (e.g. 3 mobs) -> field_leash retreat, NEVER 'stop'
        self.assertEqual(
            worker.classify_non_dead_post_fight(
                st_precombat_aggro, self_guid='9', progression=True, healthy=False,
                add_trial=True, engage_on_contact=True, encounter_fn=lambda s, g: False,
            ),
            'combat_recovery_retreat',
        )
        # Case 3: in_combat True + eligible attacker -> combat_handoff
        st_in_combat = dict(st_precombat_aggro, self=dict(st_precombat_aggro['self'], in_combat=True))
        self.assertEqual(
            worker.classify_non_dead_post_fight(
                st_in_combat, self_guid='9', progression=True, healthy=False,
                add_trial=True, engage_on_contact=True, encounter_fn=lambda s, g: True,
            ),
            'combat_handoff',
        )
        # Case 4: out of combat, no attackers, healthy -> dispatch_rejection cooldown
        st_clean = {
            'self': {'level': 35, 'health': 1909, 'max_health': 1909, 'in_combat': False, 'ghost': False},
            'visible_objects': [],
            'event_log': [],
        }
        self.assertEqual(
            worker.classify_non_dead_post_fight(
                st_clean, self_guid='9', progression=True, healthy=True,
                add_trial=True, engage_on_contact=True, encounter_fn=lambda s, g: True,
            ),
            'dispatch_rejection',
        )
        # Case 5: out of combat, no attackers, deadline/unhealthy -> stop
        self.assertEqual(
            worker.classify_non_dead_post_fight(
                st_clean, self_guid='9', progression=True, healthy=False,
                add_trial=True, engage_on_contact=True, encounter_fn=lambda s, g: True,
            ),
            'stop',
        )


if __name__ == '__main__':
    unittest.main()
