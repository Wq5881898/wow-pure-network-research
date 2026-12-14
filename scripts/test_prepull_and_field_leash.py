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

    def test_search_move_hp_ratio_aligns_with_eat_threshold_while_preserving_prepull_ratio(self):
        old_p = dict(worker.P)
        try:
            worker.P.clear()
            worker.P.update(engage_on_contact_trial=True)
            # Without consumables enabled, movement floor equals search_hp_ratio (0.75).
            self.assertEqual(worker.search_hp_ratio(), 0.75)
            self.assertEqual(worker.search_move_hp_ratio(), 0.75)
            # With consumables enabled (eat_below_hp_ratio=0.72), movement floor drops to 0.72
            # so ObservedNav / healthy_search allow walking while passively regenerating 72% -> 75%+,
            # while target_engage_min_ratio strictly preserves the 0.75 pre-pull safety line.
            worker.P['consumables'] = {'enabled': True, 'eat_below_hp_ratio': 0.72, 'stop_hp_ratio': 0.82}
            self.assertEqual(worker.search_move_hp_ratio(), 0.72)
            self.assertEqual(worker.search_hp_ratio(), 0.75)
            self.assertEqual(worker.target_engage_min_ratio(38, 38), 0.75)
            # If eat_below_hp_ratio >= search_hp_ratio, movement floor stays clamped at search_hp_ratio.
            worker.P['consumables'] = {'enabled': True, 'eat_below_hp_ratio': 0.80}
            self.assertEqual(worker.search_move_hp_ratio(), 0.75)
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
    def test_relogin_retaliation_and_95_percent_action_boundary(self):
        import struct
        from warrior_combat import decode_initial_spell_cooldowns, RETALIATION
        raw=struct.pack('<BHIHHIHHII',0,1,RETALIATION,0,1,RETALIATION,0,0,106000,0)
        self.assertEqual(decode_initial_spell_cooldowns(raw),{RETALIATION:106.0})
        self.assertIsNone(decode_initial_spell_cooldowns(raw[:-1]))
        self.addCleanup(worker.configure,worker.RUN,worker.PLAN)
        worker.configure('fixture_95',ROOT/'data/stages/55_jadefire_sweep_trial.json',char_guid='9')
        self.assertEqual(worker.search_move_hp_ratio(),.95)
        self.assertEqual(worker.target_engage_min_ratio(55,53),.95)
        st={'self':{'health':3200,'max_health':3369,'level':55,'in_combat':False},
            'visible_objects':[], 'transport_poll':{'caught_up':True}}
        self.assertIsNone(worker.jadefire_planned_pack(st,set(),self_guid='9',now=0,risks_for_unit=lambda _:()))
        st['self']['health']=3201
        self.assertEqual(worker.jadefire_planned_pack(st,set(),self_guid='9',now=0,risks_for_unit=lambda _:()),set())

    def test_no_burst_peels_only_after_confirmed_pack_death(self):
        triple={'mode':'try_burst','baseline':1,'cursor':100,'ids':['a','b','c']}
        st={'transport_poll':{'caught_up':True},'event_log':[
            {'sequence':99,'guid':'a','fields':{'24':0}},
            {'sequence':101,'guid':'x','fields':{'24':0}},
            {'sequence':102,'kind':'attack_stop','attack':{'target_guid':'a','target_dead':False}}]}
        self.assertIsNone(worker.triple_kill_decision(triple,st,1))
        st['event_log'].append({'sequence':103,'guid':'b','fields':{'24':0}})
        burst=dict(triple)
        self.assertIsNone(worker.triple_kill_decision(burst,st,2))
        self.assertEqual(burst['mode'],'burst')
        self.assertEqual(worker.triple_kill_decision(triple,st,1),'jadefire_peel_after_one')
        self.assertEqual(triple['dead_guid'],'b')

    def test_aggressive_jadefire_counts_helpers_and_reconciles_up_to_three(self):
        self.addCleanup(worker.configure, worker.RUN, worker.PLAN)
        worker.configure('fixture_jadefire_pack', ROOT / 'data/stages/55_jadefire_sweep_trial.json', char_guid='9')
        here = [6500., -900., 473.]
        units = [{'guid':str(i), 'type_id':3, 'entry':entry, 'level':53, 'rank':0,
                  'health':3200, 'max_health':3200,
                  'movement':{'position_xyzo':[here[0]+12+i,*here[1:],0.]}}
                 for i,entry in enumerate((7111,7111,7108,7107), 10)]
        me = {'level':55,'health':3369,'max_health':3369,'in_combat':False}
        idle = {'self':me, 'transport_poll':{'caught_up':True}, 'visible_objects':units}
        helpers = {'10':{'11'}, '11':{'12'}}
        def plan(state, seed):
            return worker.jadefire_planned_pack(state, seed, self_guid='9', now=0,
                                              risks_for_unit=lambda u:helpers.get(u['guid'],set()))

        self.assertEqual(plan(idle, {'10'}), {'10','11','12'})
        prefix, planned = worker.patrol_forward_chunk(
            worker.points([here,[6505.,-900.,473.],[6510.,-900.,473.]]), here,
            lambda path:[{'guid':'10'},{'guid':'11'}], lambda _:False,
            planned_pack=lambda path, risks:plan(idle,{r['guid'] for r in risks}))
        self.assertEqual((worker.xyz(prefix[-1]), planned), ([6510.,-900.,473.], ('10','11','12')))
        self.assertIsNone(plan(idle, {'10','13'}))
        self.assertIsNone(plan(dict(idle,visible_objects=[*units[:2], dict(units[2],rank=1)]), {'10'}))

        def encounter(state, guid):
            ids = worker.directed_attacker_ids(state,'9') | ({guid} if guid else set())
            return worker.jadefire_pack_units(state,ids,now=0) is not None

        for count in (1,2,3,4):
            with self.subTest(attackers=count):
                state = dict(idle, self=dict(me,in_combat=True), event_log=[
                    {'kind':'attack_start','attack':{'attacker_guid':u['guid'],'target_guid':'9'}} for u in units[:count]])
                action, detail = worker.evaluate_reconcile_incoming_action(
                    state, here, {'origin':here}, self_guid='9', health_floor=820,
                    encounter_fn=encounter, now_ms=0, non_closing_seconds=1, hostile={7107,7108,7111})
                if count < 4:
                    self.assertEqual((action, detail['unit']['guid']), ('step_in','10'))
                else:
                    self.assertEqual((action,detail['reason']), ('retreat','jadefire_four_attackers'))
                    stopped,_ = worker.evaluate_refresh_guard(state,'10',types.SimpleNamespace(terminal='dead'),
                        0,60,1,820,True,encounter,55)
                    self.assertEqual(stopped[0], 'jadefire_four_attackers')

    def test_jadefire_single_pursuer_interrupts_retreat_before_the_next_move(self):
        self.addCleanup(worker.configure, worker.RUN, worker.PLAN)
        worker.configure('fixture_jadefire_pursuer', ROOT / 'data/stages/55_jadefire_sweep_trial.json', char_guid='9')
        start = [6490., -875., 470.]
        anchor = [6490., -1005., 470.]
        pursuer = {'guid':'betrayer', 'entry':7108, 'type_id':3, 'rank':0, 'level':53,
                   'health':3189, 'max_health':3189}

        def snapshot(here, *, attack=True, health=2274, rank=0, caught_up=True):
            hit = {'kind':'attack_start','attack':{'attacker_guid':'betrayer','target_guid':'9'}}
            return {'self':{'guid':'9','level':55,'health':health,'max_health':3369,'in_combat':attack},
                    'visible_objects':[dict(pursuer, rank=rank, movement={'position_xyzo':
                                       [here[0],here[1]+36.4,here[2],0.]})],
                    'event_log':[hit] if attack else [], 'transport_poll':{'caught_up':caught_up}}

        def handoff(state, here, escape):
            return worker.patrol_retreat_handoff(state, here, escape, self_guid='9', health_floor=820,
                       encounter_fn=lambda st,g: bounded_encounter(st,'9',g), now_ms=0.)

        for changes in ({'attack':False}, {'health':0}, {'rank':1}, {'caught_up':False}):
            self.assertIsNone(handoff(snapshot(start, **changes), start, {'origin':start}))
        self.assertEqual(handoff(snapshot(start,health=1200),start,{'origin':start})['reason'],
                         'jadefire_hold_confirmed_pack')
        two = snapshot(start)
        two['event_log'].append({'kind':'attack_start','attack':{'attacker_guid':'other','target_guid':'9'}})
        self.assertIsNone(handoff(two, start, {'origin':start}))

        for already_attacked in (True, False):
            with self.subTest(already_attacked=already_attacked):
                pos = [start]
                escape = [dict(origin=start, safe_anchor=anchor,
                               points=worker.points([[6490., y, 470.] for y in range(-875, -1006, -5)]))]
                calls = []

                def rpc(method, params):
                    calls.append(method)
                    if method == 'bridge.follow_path':
                        return {'result':{'submittedPosition':worker.xyz(params['points'][-1])}}
                    return {'result':{}}

                resumed, report = worker.execute_field_leash_retreat_and_resume(
                    reason='unsafe hold', kills_so_far=1, anchor=anchor, self_guid='9', hostile={7108},
                    deadline=100., stop_requested={}, get_pos=lambda:pos[0], set_pos=lambda v:pos.__setitem__(0,v),
                    get_escape=lambda:escape[0], set_escape=lambda v:escape.__setitem__(0,v),
                    drain_fn=lambda:snapshot(pos[0], attack=already_attacked or 'bridge.follow_path' in calls),
                    rpc_fn=rpc, stream_now_fn=lambda:0.,
                    wait_recovery_fn=lambda *a,**kw:self.fail('must hand off before recovery'),
                    return_to_bounds_fn=lambda:self.fail('must hand off before reentry'), inside_fn=worker.inside,
                    incoming_handoff_fn=lambda st,here:handoff(st,here,escape[0]), clock=lambda:0.)
                self.assertTrue(resumed, report)
                self.assertEqual(report['status'], 'resumed_incoming_engage')
                self.assertEqual(report['retreat_incoming']['guid'], 'betrayer')
                self.assertEqual(calls, [] if already_attacked else ['bridge.stop_attack','bridge.follow_path'])
                self.assertEqual(escape[0]['origin'], pos[0])

        pursuer['movement'] = {'position_xyzo':[6496., -875., 470., 0.]}
        self.assertEqual(worker.incoming_step_target_limit(pursuer, {'betrayer'}), 9.)
        self.assertEqual(worker.incoming_step_target_limit(pursuer, {'betrayer','other'}), 0.)

    def test_anchor_defense_requires_one_directed_ordinary_bear(self):
        bear = {'guid': 'bear', 'entry': 8958, 'level': 50, 'rank': 0, 'health': 3323,
                'type_id': 3, 'movement': {'position_xyzo': [6547, -1044, 444, 0]}}
        hit = {'kind': 'attack_start', 'attack': {'attacker_guid': 'bear', 'target_guid': '9'}}
        state = {'self': {'health': 2865, 'level': 54, 'in_combat': True}, 'visible_objects': [bear],
                 'event_log': [hit], 'transport_poll': {'caught_up': True}}
        self.assertEqual(worker.anchor_defense_target(state, '9', [8958]), bear)
        for changes in (
            {'event_log': []},
            {'event_log': [hit, {'kind': 'attack_start', 'attack': {'attacker_guid': 'other', 'target_guid': '9'}}]},
            {'visible_objects': [{**bear, 'rank': 1}]},
            {'transport_poll': {'caught_up': False}},
        ):
            self.assertIsNone(worker.anchor_defense_target({**state, **changes}, '9', [8958]))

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

    def test_jadefire_field_resume_skips_unsafe_landing_and_preserves_logout_route(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_jadefire_nearby', ROOT / 'data/stages/54_56_felwood_jadefire_south.json', char_guid='9')
        start = [6490., -875., 470.]
        anchor = [6490., -1005., 470.]
        pos = [start]
        esc = [{'origin': start, 'safe_anchor': anchor,
                'points': worker.points([[6490., y, 470.] for y in range(-875, -1006, -5)])}]
        now = [100.]
        clean = [False]
        landings = []
        recovery_positions = []

        def drain():
            combat = not landings
            nearby = [{'guid': 'ordinary', 'entry': 7108, 'rank': 0, 'level': 53, 'health': 2600,
                       'movement': {'position_xyzo': [*pos[0], 0]}}] if len(landings) == 1 else []
            return {'self': {'level': 54, 'health': 3289 if clean[0] else 1900, 'max_health': 3289,
                             'ghost': False, 'in_combat': combat}, 'visible_objects': nearby,
                    'event_log': [], 'transport_poll': {'caught_up': True}, 'errors': []}

        def rpc(method, params):
            if method == 'bridge.follow_path':
                landed = list(worker.xyz(params['points'][-1]))
                landings.append(landed)
                return {'result': {'submittedPosition': landed}}
            return {'result': {}}

        def recover(_deadline, *, target_ratio, **_kw):
            self.assertEqual(target_ratio, 1.0)
            recovery_positions.append(list(pos[0]))
            if len(recovery_positions) == 1:
                return 'incoming_engage', {}  # Don't choose to fight when re-aggroed during recovery.
            clean[0] = True
            return 'ready', {}

        resumed, rec = worker.execute_field_leash_retreat_and_resume(
            reason='profile_retreat', kills_so_far=2, anchor=anchor, self_guid='9', hostile={7108},
            deadline=900., stop_requested={'reason': None}, get_pos=lambda: pos[0],
            set_pos=lambda p: pos.__setitem__(0, p), get_escape=lambda: esc[0],
            set_escape=lambda e: esc.__setitem__(0, e), drain_fn=drain, rpc_fn=rpc,
            stream_now_fn=lambda: now[0] * 1000, wait_recovery_fn=recover,
            return_to_bounds_fn=lambda: self.fail('already within bounds'), inside_fn=worker.inside,
            target_hp_ratio=1., strict_hostile_clearance=True, clock=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
        )
        self.assertTrue(resumed)
        self.assertEqual(rec['status'], 'resumed_in_field')
        self.assertEqual(recovery_positions, landings[1:])
        self.assertEqual(rec['re_retreats'], 1)
        self.assertFalse(rec['reached_anchor'])
        self.assertEqual(esc[0]['origin'], pos[0])
        self.assertEqual(list(worker.xyz(esc[0]['points'][-1])), anchor)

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
        # Case 6: in_combat=True with pending SMSG_ATTACKSTART (directed empty) -> combat_handoff
        st_pending = {
            'self': {'level': 40, 'health': 2200, 'max_health': 2200, 'in_combat': True, 'ghost': False},
            'visible_objects': [],
            'event_log': [],
        }
        self.assertEqual(
            worker.classify_non_dead_post_fight(
                st_pending, self_guid='9', progression=True, healthy=False,
                add_trial=True, engage_on_contact=True, encounter_fn=lambda s, g: True,
            ),
            'combat_handoff',
        )

    def test_neighbor_policy_never_blocks_gadgetzan_or_non_hostile_npcs_and_triggers(self):
        from agent_wow_neighbor_policy import evaluate
        here = [-7160.0, -3770.0, 8.5]
        target = {'guid': 'tgt', 'entry': 5422, 'position': [-7158.0, -3770.0, 8.5]}
        rows = {
            5422: {'entry': 5422, 'faction': 413, 'rank': 0, 'type': 1},
            9460: {'entry': 9460, 'faction': 475, 'rank': 0, 'type': 7},
            8129: {'entry': 8129, 'faction': 474, 'rank': 0, 'type': 7},
            99001: {'entry': 99001, 'faction': 474, 'rank': 0, 'type': 7},
            16356: {'entry': 16356, 'faction': 35, 'rank': 0, 'type': 10},
            99002: {'entry': 99002, 'faction': 189, 'rank': 0, 'type': 1},
            7823: {'entry': 7823, 'faction': 12, 'rank': 1, 'type': 7},
        }
        hostile = {5422, 7823}
        state = {
            'self': {'level': 40},
            'visible_objects': [
                {'guid': 'bruiser', 'type_id': 3, 'entry': 9460, 'level': 77, 'rank': 0, 'health': 10000, 'movement': {'position_xyzo': [-7155.0, -3770.0, 8.5, 0.0]}},
                {'guid': 'vendor', 'type_id': 3, 'entry': 8129, 'level': 45, 'rank': 0, 'health': 2000, 'movement': {'position_xyzo': [-7156.0, -3768.0, 8.5, 0.0]}},
                {'guid': 'unrev_npc', 'type_id': 3, 'entry': 99001, 'level': 55, 'rank': 0, 'health': 3000, 'movement': {'position_xyzo': [-7154.0, -3770.0, 8.5, 0.0]}},
                {'guid': 'trigger', 'type_id': 3, 'entry': 16356, 'level': 60, 'rank': 0, 'health': 100, 'movement': {'position_xyzo': [-7157.0, -3770.0, 8.5, 0.0]}},
                {'guid': 'neut_far', 'type_id': 3, 'entry': 99002, 'level': 41, 'rank': 0, 'health': 1500, 'movement': {'position_xyzo': [-7145.0, -3770.0, 8.5, 0.0]}},
                {'guid': 'neut_near', 'type_id': 3, 'entry': 99002, 'level': 41, 'rank': 0, 'health': 1500, 'movement': {'position_xyzo': [-7156.0, -3770.0, 8.5, 0.0]}},
                {'guid': 'bera', 'type_id': 3, 'entry': 7823, 'level': 65, 'rank': 1, 'health': 12000, 'movement': {'position_xyzo': [-7135.0, -3770.0, 8.5, 0.0]}},
            ],
        }
        recs = {r['neighbor']: r for r in evaluate(state, target, here, 1000.0, rows, set(), True, max_defend_level_delta=3, hostile_entries=hostile)}
        self.assertFalse(recs['bruiser']['blocked'])
        self.assertFalse(recs['vendor']['blocked'])
        self.assertFalse(recs['unrev_npc']['blocked'])
        self.assertEqual(recs['unrev_npc']['reason'], 'non-hostile non-beast npc')
        self.assertFalse(recs['trigger']['blocked'])
        self.assertEqual(recs['trigger']['reason'], 'non-combat trigger/unspecified unit')
        self.assertFalse(recs['neut_far']['blocked'])
        self.assertTrue(recs['neut_near']['blocked'])
        self.assertEqual(recs['neut_near']['reason'], 'neutral wildlife; current and predicted adjacency')
        self.assertTrue(recs['bera']['blocked'])

    def test_reconcile_incoming_policy_anti_panic_non_whitelist_pending_step_in_and_cleared(self):
        self._configure_stv()
        here = [-11960.0, -70.0, 10.0]
        escape = {'origin': list(here), 'points': [dict(zip(('x', 'y', 'z'), here))]}

        # 1. 100% HP + in_combat=True + empty directed attackers -> 'pending' (NOT 0ms panic!), retreats only after 2.5s
        st_pending = {
            'self': {'level': 34, 'health': 1909, 'max_health': 1909, 'in_combat': True, 'ghost': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [],
            'event_log': [],
        }
        act0, _ = worker.evaluate_reconcile_incoming_action(
            st_pending, here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=1000.0, elapsed_pending=0.0, pending_timeout=2.5,
        )
        self.assertEqual(act0, 'pending')
        act15, _ = worker.evaluate_reconcile_incoming_action(
            st_pending, here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=2500.0, elapsed_pending=1.5, pending_timeout=2.5,
        )
        self.assertEqual(act15, 'pending')
        act26, det26 = worker.evaluate_reconcile_incoming_action(
            st_pending, here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=3600.0, elapsed_pending=2.6, pending_timeout=2.5,
        )
        self.assertEqual(act26, 'retreat')
        self.assertEqual(det26['reason'], 'pending_attacker_timeout')

        # 2. Combat cleared naturally -> 'cleared' (NOT retreat!)
        st_cleared = dict(st_pending, self=dict(st_pending['self'], in_combat=False))
        act_c, _ = worker.evaluate_reconcile_incoming_action(
            st_cleared, here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=1000.0,
        )
        self.assertEqual(act_c, 'cleared')

        # 3. Non-whitelist ordinary fightable mob (entry 5429 not in STV entries): melee -> contact; 7.5yd -> step_in; 16yd -> step_in
        def make_mob_state(dist_x, *, rank=0, lv=35, hp=1909):
            return {
                'self': {'level': 34, 'health': hp, 'max_health': 1909, 'in_combat': True, 'ghost': False},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [{
                    'guid': 'non_wl_1', 'type_id': 3, 'entry': 5429, 'level': lv, 'rank': rank,
                    'health': 1500, 'max_health': 1500,
                    'movement': {'position_xyzo': [here[0] + dist_x, here[1], here[2], 0.0]},
                }],
                'event_log': [{'kind': 'attack_start', 'attack': {'attacker_guid': 'non_wl_1', 'target_guid': '9'}}],
            }
        act_m, det_m = worker.evaluate_reconcile_incoming_action(
            make_mob_state(3.5), here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=1000.0,
        )
        self.assertEqual(act_m, 'contact')
        self.assertEqual(det_m['unit']['guid'], 'non_wl_1')

        # Melee-desync at 7.5 yd: waits briefly, then steps in at >=0.4s, never steps in twice
        act_w, _ = worker.evaluate_reconcile_incoming_action(
            make_mob_state(7.5), here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=1000.0, non_closing_seconds=0.1,
        )
        self.assertEqual(act_w, 'wait')
        act_si, _ = worker.evaluate_reconcile_incoming_action(
            make_mob_state(7.5), here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=1000.0, non_closing_seconds=0.5, stepped_in=False,
        )
        self.assertEqual(act_si, 'step_in')
        act_si2, _ = worker.evaluate_reconcile_incoming_action(
            make_mob_state(7.5), here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=1000.0, non_closing_seconds=1.5, stepped_in=True,
        )
        self.assertEqual(act_si2, 'wait')

        # Ranged / stuck mob at 16 yd: steps in at >=0.8s
        act_r, _ = worker.evaluate_reconcile_incoming_action(
            make_mob_state(16.0), here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=1000.0, non_closing_seconds=0.9, stepped_in=False,
        )
        self.assertEqual(act_r, 'step_in')

        # Rare/elite non-whitelist mob -> STILL retreats!
        act_rare, _ = worker.evaluate_reconcile_incoming_action(
            make_mob_state(3.5, rank=4), here, escape, self_guid='9', health_floor=450,
            encounter_fn=lambda s, g: True, now_ms=1000.0,
        )
        self.assertEqual(act_rare, 'retreat')

    def test_plus3_single_attacker_vs_multi_attacker_plus2_cap(self):
        from agent_wow_field_guard import assess
        self._configure_stv()
        worker.P['start_level'] = 40
        worker.P['stop_level'] = 44
        worker.P['level_band'] = [40, 44]
        worker.P['max_target_level_delta'] = 2
        worker.P['max_defend_level_delta'] = 3
        worker.P['multi_attacker_max_level_delta'] = 2
        worker.P['max_simultaneous_attackers'] = 2
        here = [-11960.0, -70.0, 10.0]
        escape = {'origin': list(here), 'points': [dict(zip(('x', 'y', 'z'), here))]}

        self.assertAlmostEqual(worker.single_attacker_engage_min_ratio(40, 43), 0.72)
        self.assertIsNone(worker.single_attacker_engage_min_ratio(40, 44))
        self.assertEqual(worker.multi_attacker_max_level_delta(), 2)

        def make_state(hp, mobs):
            return {
                'self': {'level': 40, 'health': hp, 'max_health': 2219, 'in_combat': True, 'ghost': False},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [
                    {
                        'guid': g, 'type_id': 3, 'entry': 5423, 'level': lv, 'rank': r,
                        'health': 2400, 'max_health': 2400,
                        'movement': {'position_xyzo': [here[0] + 3.0, here[1], here[2], 0.0]},
                    }
                    for g, lv, r in mobs
                ],
                'event_log': [{'kind': 'attack_start', 'attack': {'attacker_guid': g, 'target_guid': '9'}} for g, _, _ in mobs],
            }
        enc = lambda s, g: bounded_encounter(s, '9', g, max_level_delta=3, max_attackers=2, multi_max_level_delta=2)
        # Single +3 ordinary mob: allowed at >=72% HP, retreats at 65% HP
        st_1_p3 = make_state(1800, [('m1', 43, 0)])
        self.assertTrue(enc(st_1_p3, 'm1'))
        dec, _ = worker.evaluate_recovery_incoming(st_1_p3, here, escape, 680, enc, 1000.0)
        self.assertEqual(dec, 'engage')
        dec_low, _ = worker.evaluate_recovery_incoming(make_state(1400, [('m1', 43, 0)]), here, escape, 680, enc, 1000.0)
        self.assertEqual(dec_low, 'retreat')

        # 1v2 with a +3 mob -> capped at multi_attacker_max_level_delta=2 -> REJECTED!
        st_2_p3 = make_state(2219, [('m1', 43, 0), ('m2', 41, 0)])
        self.assertFalse(enc(st_2_p3, 'm1'))
        dec_2_p3, _ = worker.evaluate_recovery_incoming(st_2_p3, here, escape, 680, enc, 1000.0)
        self.assertEqual(dec_2_p3, 'retreat')
        proof = types.SimpleNamespace(terminal='alive', recovery_required=False, reasons=())
        stopped_2_p3, _ = worker.evaluate_refresh_guard(st_2_p3, 'm1', proof, 1000.0, 999.0, 10.0, 680, True, enc, 10)
        self.assertIsNotNone(stopped_2_p3)
        self.assertEqual(stopped_2_p3[0], 'refresh_multi_attacker_retreat')

        # 1v2 with two <=+2 mobs -> ALLOWED!
        st_2_p2 = make_state(2219, [('m1', 42, 0), ('m2', 41, 0)])
        self.assertTrue(enc(st_2_p2, 'm1'))
        dec_2_p2, _ = worker.evaluate_recovery_incoming(st_2_p2, here, escape, 680, enc, 1000.0)
        self.assertEqual(dec_2_p2, 'engage')

        # Field guard: lv 43 ordinary mob is NOT a 35yd high_danger bubble when max_defend_level_delta=3; lv 44 and rare STILL ARE!
        st_fg = {
            'self': {'level': 40},
            'transport_poll': {'caught_up': True},
            'visible_objects': [
                {'guid': 'ord43', 'entry': 5423, 'level': 43, 'rank': 0, 'health': 2400, 'movement': {'position_xyzo': [here[0] + 25.0, here[1], here[2], 0.0]}},
                {'guid': 'ord44', 'entry': 5423, 'level': 44, 'rank': 0, 'health': 2500, 'movement': {'position_xyzo': [here[0] + 28.0, here[1], here[2], 0.0]}},
                {'guid': 'rare43', 'entry': 8208, 'level': 43, 'rank': 4, 'health': 2600, 'movement': {'position_xyzo': [here[0] + 30.0, here[1], here[2], 0.0]}},
            ],
        }
        fg = {r['guid']: r for r in assess(st_fg, here, [dict(zip(('x', 'y', 'z'), here))], None, {5423, 8208}, 1000.0, set(), max_level_delta=2, max_defend_level_delta=3, allow_pass_fightable=True)}
        self.assertFalse(fg['ord43']['high_danger'])
        self.assertFalse(fg['ord43']['blocked'])
        self.assertTrue(fg['ord44']['high_danger'])
        self.assertTrue(fg['ord44']['blocked'])
        self.assertTrue(fg['rare43']['high_danger'])
        self.assertTrue(fg['rare43']['blocked'])

    def test_can_recover_out_of_combat_in_place_prevents_dot_panic_flee(self):
        self._configure_stv()
        ratio = worker.search_move_hp_ratio()
        st_dot = {
            'self': {'level': 34, 'health': int(1909 * ratio) - 50, 'max_health': 1909, 'in_combat': False, 'ghost': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [],
            'event_log': [],
        }
        self.assertTrue(worker.can_recover_out_of_combat_in_place(
            st_dot, self_guid='9', health_floor=450, deadline=1000.0, mono_now=100.0,
        ))
        # Healthy HP (>= search_move_hp_ratio) -> False
        st_ok = dict(st_dot, self=dict(st_dot['self'], health=int(1909 * ratio) + 10))
        self.assertFalse(worker.can_recover_out_of_combat_in_place(
            st_ok, self_guid='9', health_floor=450, deadline=1000.0, mono_now=100.0,
        ))
        # In combat -> False
        st_combat = dict(st_dot, self=dict(st_dot['self'], in_combat=True))
        self.assertFalse(worker.can_recover_out_of_combat_in_place(
            st_combat, self_guid='9', health_floor=450, deadline=1000.0, mono_now=100.0,
        ))
        # At/below combat floor -> False
        st_low = dict(st_dot, self=dict(st_dot['self'], health=450))
        self.assertFalse(worker.can_recover_out_of_combat_in_place(
            st_low, self_guid='9', health_floor=450, deadline=1000.0, mono_now=100.0,
        ))

    def test_corridor_path_safe_passes_fightable_ordinary_blocks_elite_bera(self):
        from agent_wow_field_guard import assess
        origin = [-7168.0, -3778.0, 8.5]
        pts = [dict(zip(('x', 'y', 'z'), origin)), {'x': -7065.0, 'y': -3600.0, 'z': 9.7}]
        st_ord = {
            'self': {'level': 40},
            'transport_poll': {'caught_up': True},
            'visible_objects': [
                {'guid': 'scorp', 'entry': 5422, 'level': 41, 'rank': 0, 'health': 1800, 'movement': {'position_xyzo': [-7065.0, -3610.0, 9.7, 0.0]}},
            ],
        }
        st_bera = {
            'self': {'level': 40},
            'transport_poll': {'caught_up': True},
            'visible_objects': [
                {'guid': 'bera', 'entry': 7823, 'level': 65, 'rank': 1, 'health': 12000, 'movement': {'position_xyzo': [-7145.0, -3758.0, 8.5, 0.0]}},
            ],
        }
        def _assess(st, orig, ps, tgt=None, *, allow_pass_fightable=False):
            return not any(
                r['blocked'] for r in assess(
                    st, orig, ps, tgt, {5422, 7823}, 1000.0, set(),
                    max_level_delta=2, max_defend_level_delta=3, allow_pass_fightable=allow_pass_fightable,
                )
            )
        self.assertEqual(worker.corridor_path_safe(st_ord, origin, pts, assess_path_fn=_assess, allow_pass_fightable=True), (True, True))
        self.assertEqual(worker.corridor_path_safe(st_ord, origin, pts, assess_path_fn=_assess, allow_pass_fightable=False), (False, False))
        self.assertEqual(worker.corridor_path_safe(st_bera, origin, pts, assess_path_fn=_assess, allow_pass_fightable=True), (False, False))


class ThreeInOneTanarisV2FixesTests(unittest.TestCase):
    def _configure_tanaris(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_tanaris_v2', ROOT / 'data/stages/40_44_tanaris_gadgetzan.json', char_guid='9')
        worker.P['_active_bounds_rects'] = [list(worker.P['bounds'])]

    def test_1v2_plus3_ordinary_finishes_while_plus4_elite_and_3plus_retreat(self):
        from warrior_combat import commit_to_kill_allowed
        self._configure_tanaris()
        cfg = json.loads((ROOT / 'data/stages/40_44_tanaris_gadgetzan.json').read_text(encoding='utf-8'))
        self.assertEqual(cfg['max_defend_level_delta'], 3)
        self.assertEqual(cfg['multi_attacker_max_level_delta'], 3)
        self.assertEqual(cfg['max_simultaneous_attackers'], 2)
        self.assertAlmostEqual(cfg['multi_attacker_engage_min_ratio'], 0.40)

        here = [-7120.0, -3520.0, 10.0]
        escape = {'origin': list(here), 'points': [dict(zip(('x', 'y', 'z'), here))]}
        proof = types.SimpleNamespace(terminal='alive', recovery_required=False, reasons=())

        def mk_state(hp, mobs, *, max_hp=2219):
            return {
                'self': {'guid': '9', 'level': 40, 'health': hp, 'max_health': max_hp, 'in_combat': True, 'ghost': False},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [
                    {
                        'guid': g, 'type_id': 3, 'entry': 5422, 'level': lv, 'rank': r,
                        'health': mhp, 'max_health': 2400, 'health_transmitted': True,
                        'movement': {'position_xyzo': [here[0] + 3.0, here[1], here[2], 0.0]},
                    }
                    for g, lv, r, mhp in mobs
                ],
                'event_log': [
                    {'sequence': idx + 1, 'kind': 'attack_start', 'attack': {'attacker_guid': g, 'target_guid': '9'}}
                    for idx, (g, _, _, _) in enumerate(mobs)
                ],
            }

        enc = lambda s, g: bounded_encounter(
            s, '9', g,
            max_level_delta=worker.max_defend_level_delta(),
            max_attackers=worker.max_simultaneous_attackers(),
            multi_max_level_delta=worker.multi_attacker_max_level_delta(),
        )

        # 1) 1v2 with +3 ordinary mob (lv43 + lv41 vs lv40) at 45% HP -> engage & finish!
        st_1v2_p3 = mk_state(1000, [('m1', 43, 0, 2400), ('m2', 41, 0, 2400)])
        self.assertTrue(enc(st_1v2_p3, 'm1'))
        dec, _ = worker.evaluate_recovery_incoming(st_1v2_p3, here, escape, 680, enc, 1000.0)
        self.assertEqual(dec, 'engage')
        eff_2, multi_2 = worker.effective_combat_floor(st_1v2_p3, 680, self_guid='9')
        self.assertTrue(multi_2)
        self.assertLessEqual(eff_2, 450)  # <= 20% low floor, NOT raised to 35% (777)

        # At 500 HP (below 680 base floor, above 20% = 444): still fights 1v2 +3 without retreat!
        st_1v2_500 = mk_state(500, [('m1', 43, 0, 900), ('m2', 41, 0, 2400)])
        stopped_500, _ = worker.evaluate_refresh_guard(st_1v2_500, 'm1', proof, 1000.0, 9999.0, 10.0, 680, True, enc, 10)
        self.assertIsNone(stopped_500)

        # Below 20% floor (400 HP) with target_hp < self_hp (360 < 400): commits to kill!
        st_1v2_commit = mk_state(400, [('m1', 43, 0, 360), ('m2', 41, 0, 2400)])
        ok_c, det_c = commit_to_kill_allowed(st_1v2_commit, st_1v2_commit['visible_objects'][0], 444)
        self.assertTrue(ok_c)
        stopped_c, _ = worker.evaluate_refresh_guard(st_1v2_commit, 'm1', proof, 1000.0, 9999.0, 10.0, 680, True, enc, 11)
        self.assertIsNone(stopped_c)

        # Below 12% extreme anti-burst floor (250/2219 = 11.3%): MUST retreat even in execute range!
        st_1v2_burst = mk_state(250, [('m1', 43, 0, 200), ('m2', 41, 0, 2400)])
        ok_b, _ = commit_to_kill_allowed(st_1v2_burst, st_1v2_burst['visible_objects'][0], 444)
        self.assertFalse(ok_b)

        # 2) 1v2 with +4 mob (lv44 vs lv40) -> STILL retreats!
        st_1v2_p4 = mk_state(2000, [('m1', 44, 0, 2400), ('m2', 41, 0, 2400)])
        self.assertFalse(enc(st_1v2_p4, 'm1'))
        stopped_p4, _ = worker.evaluate_refresh_guard(st_1v2_p4, 'm1', proof, 1000.0, 9999.0, 10.0, 680, True, enc, 12)
        self.assertIsNotNone(stopped_p4)
        self.assertEqual(stopped_p4[0], 'refresh_multi_attacker_retreat')

        # 3) 1v2 with elite (rank=1) -> STILL retreats!
        st_1v2_el = mk_state(2000, [('m1', 41, 1, 2400), ('m2', 41, 0, 2400)])
        stopped_el, _ = worker.evaluate_refresh_guard(st_1v2_el, 'm1', proof, 1000.0, 9999.0, 10.0, 680, True, enc, 13)
        self.assertIsNotNone(stopped_el)
        self.assertEqual(stopped_el[0], 'refresh_multi_attacker_retreat')

        # 4) 3+ attackers -> floor raised to 35% (777) AND retreats!
        st_1v3 = mk_state(2000, [('m1', 40, 0, 2400), ('m2', 40, 0, 2400), ('m3', 40, 0, 2400)])
        eff_3, multi_3 = worker.effective_combat_floor(st_1v3, 680, self_guid='9')
        self.assertTrue(multi_3)
        self.assertEqual(eff_3, int(round(2219 * 0.35)))
        stopped_3, _ = worker.evaluate_refresh_guard(st_1v3, 'm1', proof, 1000.0, 9999.0, 10.0, 680, True, enc, 14)
        self.assertIsNotNone(stopped_3)
        self.assertEqual(stopped_3[0], 'refresh_multi_attacker_retreat')

        # 5) Post-kill handoff to remaining 2nd ordinary mob at 500 HP (<= 680, > 15% = 333) -> continues!
        st_handoff_ok = mk_state(500, [('m2', 43, 0, 1800)])
        self.assertEqual(
            worker.should_handoff_post_kill_attacker(st_handoff_ok, self_guid='9', encounter_fn=enc, base_floor=680),
            (True, True),
        )
        # Remaining mob has lower HP than self (280 self vs 200 mob, even below 15% floor) -> continues!
        st_handoff_adv = mk_state(280, [('m2', 42, 0, 200)])
        self.assertEqual(
            worker.should_handoff_post_kill_attacker(st_handoff_adv, self_guid='9', encounter_fn=enc, base_floor=680),
            (True, True),
        )
        # Too low (280 <= 333) and mob healthy (1500) -> does NOT hand off!
        st_handoff_low = mk_state(280, [('m2', 42, 0, 1500)])
        self.assertEqual(
            worker.should_handoff_post_kill_attacker(st_handoff_low, self_guid='9', encounter_fn=enc, base_floor=680),
            (False, False),
        )
        # Remaining mob is elite -> does NOT hand off!
        st_handoff_elite = mk_state(500, [('m2', 41, 1, 400)])
        self.assertEqual(
            worker.should_handoff_post_kill_attacker(st_handoff_elite, self_guid='9', encounter_fn=enc, base_floor=680),
            (False, False),
        )

    def test_is_field_leash_safe_stops_on_static_ordinary_mob_blocks_elite_plus4_and_combat(self):
        self._configure_tanaris()
        here = [-7020.0, -3610.0, 10.0]

        def mk_leash_state(objs, *, in_combat=False, attackers=()):
            return {
                'self': {'guid': '9', 'level': 40, 'health': 900, 'max_health': 2219, 'in_combat': in_combat, 'ghost': False},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': objs,
                'event_log': [
                    {'sequence': i + 1, 'kind': 'attack_start', 'attack': {'attacker_guid': g, 'target_guid': '9'}}
                    for i, g in enumerate(attackers)
                ],
            }

        # Static non-combat ordinary lv42 mob 10yd away -> leashed_and_safe!
        ord_mob = {'guid': 'ord1', 'type_id': 3, 'entry': 5422, 'level': 42, 'rank': 0, 'health': 2000, 'movement': {'position_xyzo': [here[0] + 10.0, here[1], here[2], 0.0]}}
        ok_ord, why_ord = worker.is_field_leash_safe(mk_leash_state([ord_mob]), here, self_guid='9', hostile={5422, 7823}, now_ms=1000.0)
        self.assertTrue(ok_ord)
        self.assertEqual(why_ord, 'leashed_and_safe')

        # Elite nearby -> STILL blocked!
        elite_mob = {'guid': 'el1', 'type_id': 3, 'entry': 7823, 'level': 42, 'rank': 1, 'health': 5000, 'movement': {'position_xyzo': [here[0] + 20.0, here[1], here[2], 0.0]}}
        ok_el, why_el = worker.is_field_leash_safe(mk_leash_state([elite_mob]), here, self_guid='9', hostile={5422, 7823}, now_ms=1000.0)
        self.assertFalse(ok_el)
        self.assertEqual(why_el, 'immediate_hostile_threat')

        # +4 mob nearby (lv44 vs lv40) -> STILL blocked!
        p4_mob = {'guid': 'p4', 'type_id': 3, 'entry': 5422, 'level': 44, 'rank': 0, 'health': 2400, 'movement': {'position_xyzo': [here[0] + 20.0, here[1], here[2], 0.0]}}
        ok_p4, why_p4 = worker.is_field_leash_safe(mk_leash_state([p4_mob]), here, self_guid='9', hostile={5422, 7823}, now_ms=1000.0)
        self.assertFalse(ok_p4)
        self.assertEqual(why_p4, 'immediate_hostile_threat')

        # Still in combat -> STILL blocked!
        ok_c, why_c = worker.is_field_leash_safe(mk_leash_state([ord_mob], in_combat=True, attackers=('ord1',)), here, self_guid='9', hostile={5422}, now_ms=1000.0)
        self.assertFalse(ok_c)
        self.assertEqual(why_c, 'still_in_combat')

    def test_return_inside_bounds_partial_retry_sorting_chunk_caps_and_narrowed_fallback(self):
        self._configure_tanaris()
        # 1) move_chunk_caps for return_to_bounds is (12, 18) instead of (7, 7)
        self.assertEqual(worker.move_chunk_caps('return_to_bounds', worker.P), (12, 18))

        # 2) partial_return_to_bounds retries from new actual pos with allow_pass_fightable=True and succeeds!
        start_out = [-7065.0, -3640.0, 10.0]
        mid_out = [-7065.0, -3615.0, 10.0]
        pos = [list(start_out)]
        move_calls = []
        calm_state = {
            'self': {'guid': '9', 'level': 40, 'health': 2000, 'max_health': 2219, 'in_combat': False, 'ghost': False},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [],
            'event_log': [],
        }

        def surface_fn(a, b):
            return [{'x': a[0], 'y': a[1], 'z': a[2]}, {'x': b[0], 'y': b[1], 'z': b[2]}]

        def move_fn(ps, phase, allow_pass_fightable=False):
            move_calls.append((phase, allow_pass_fightable, list(pos[0]), dict(ps[-1])))
            if not allow_pass_fightable:
                pos[0] = list(mid_out)  # advances partway then stops for ordinary mob
                return False
            pos[0] = [ps[-1]['x'], ps[-1]['y'], ps[-1]['z']]
            return True

        ok, rec = worker.return_inside_bounds(
            here=start_out,
            rects=[worker.P['bounds']],
            inside_fn=worker.inside,
            surface_fn=surface_fn,
            assess_path_fn=lambda s, h, ps, t=None, allow_pass_fightable=False: True,
            move_fn=move_fn,
            drain_fn=lambda: calm_state,
            get_pos=lambda: pos[0],
        )
        self.assertTrue(ok)
        self.assertEqual(rec['status'], 'returned_to_bounds')
        self.assertTrue(rec['pass_through'])
        self.assertTrue(worker.inside(pos[0]))
        self.assertEqual(len(move_calls), 2)
        self.assertFalse(move_calls[0][1])
        self.assertTrue(move_calls[1][1])
        self.assertEqual(move_calls[1][2], mid_out)

        # 3) extra_candidates sorted by distance & deferred fightable pass-through NEVER misreported as high_danger_blocked!
        far_pt = [-7350.0, -3470.0, 10.0]
        near_pt = [-7065.0, -3595.0, 10.0]
        surf_targets = []
        pos2 = [list(start_out)]

        def surface_track(a, b):
            surf_targets.append(list(b[:3]))
            return [{'x': a[0], 'y': a[1], 'z': a[2]}, {'x': b[0], 'y': b[1], 'z': b[2]}]

        ok2, rec2 = worker.return_inside_bounds(
            here=start_out,
            rects=[worker.P['bounds']],
            inside_fn=worker.inside,
            surface_fn=surface_track,
            assess_path_fn=lambda s, h, ps, t=None, allow_pass_fightable=False: bool(allow_pass_fightable),
            move_fn=lambda ps, ph, allow_pass_fightable=False: (pos2.__setitem__(0, [ps[-1]['x'], ps[-1]['y'], ps[-1]['z']]) or True),
            drain_fn=lambda: calm_state,
            get_pos=lambda: pos2[0],
            extra_candidates=[far_pt, near_pt],
        )
        self.assertTrue(ok2)
        self.assertLess(surf_targets.index(near_pt), surf_targets.index(far_pt))
        self.assertFalse(any(a.get('status') == 'high_danger_blocked' for a in rec2['attempts']))

        # 4) execute_field_leash_retreat_and_resume: transient non-high-danger return_to_bounds failure retries without fallback!
        anchor = list(worker.P['login_anchor'])
        pts = [
            {'x': -7065.0 + (anchor[0] + 7065.0) * (i / 10), 'y': -3610.0 + (anchor[1] + 3610.0) * (i / 10), 'z': 10.0}
            for i in range(11)
        ]
        pos3 = [-7065.0, -3610.0, 10.0]
        esc3 = [{'origin': list(pos3), 'points': list(pts), 'safe_anchor': list(anchor)}]
        now3 = [100.0]
        ret_calls = [0]
        fb_calls = [0]

        def ret_bounds_transient():
            ret_calls[0] += 1
            if ret_calls[0] == 1:
                return False, {'status': 'move_stopped_pass_through', 'high_danger_blocked': False}
            pos3[:] = [-7065.0, -3595.0, 10.0]
            return True, {'status': 'returned_to_bounds', 'actual': list(pos3)}

        resumed3, rec3 = worker.execute_field_leash_retreat_and_resume(
            reason='combat_recovery_retreat', kills_so_far=5, anchor=anchor, self_guid='9', hostile={5422},
            deadline=900.0, stop_requested={'reason': None},
            get_pos=lambda: pos3, set_pos=lambda l: pos3.__setitem__(slice(None), list(l[:3])),
            get_escape=lambda: esc3[0], set_escape=lambda e: esc3.__setitem__(0, e),
            drain_fn=lambda: calm_state,
            rpc_fn=lambda m, p: {'result': {'submittedPosition': [p['points'][-1]['x'], p['points'][-1]['y'], p['points'][-1]['z'], 0.0]}} if m == 'bridge.follow_path' else {'result': {}},
            stream_now_fn=lambda: now3[0] * 1000.0,
            wait_recovery_fn=lambda *a, **kw: ('ready', {'health': 2000, 'max_health': 2219}),
            return_to_bounds_fn=ret_bounds_transient,
            inside_fn=worker.inside,
            fallback_anchor_resume_fn=lambda: (fb_calls.__setitem__(0, fb_calls[0] + 1) or True, {'status': 'resumed'}),
            clock=lambda: now3[0], wall_clock=lambda: now3[0], sleep=lambda s: now3.__setitem__(0, now3[0] + s),
        )
        self.assertTrue(resumed3)
        self.assertEqual(rec3['status'], 'resumed_in_field')
        self.assertEqual(ret_calls[0], 2)
        self.assertEqual(fb_calls[0], 0)

    def test_dynamic_search_chunk_caps_open_28yd_vs_near_18yd(self):
        self._configure_tanaris()
        here = [-7150.0, -3520.0, 10.0]
        hostile = {5422, 5423}
        st_open = {
            'self': {'guid': '9', 'level': 40, 'health': 2219, 'max_health': 2219},
            'visible_objects': [
                {'guid': 'far_mob', 'type_id': 3, 'entry': 5422, 'level': 41, 'rank': 0, 'health': 2000, 'movement': {'position_xyzo': [here[0] + 55.0, here[1], here[2], 0.0]}},
                {'guid': 'dead_near', 'type_id': 3, 'entry': 5422, 'level': 41, 'rank': 0, 'health': 0, 'movement': {'position_xyzo': [here[0] + 10.0, here[1], here[2], 0.0]}},
            ],
        }
        self.assertTrue(worker.is_open_search_area(st_open, here, 1000.0, hostile=hostile, self_guid='9'))
        self.assertEqual(worker.move_chunk_caps('search', worker.P, open_search=True), (12, 28))

        st_near_hostile = {
            'self': {'guid': '9', 'level': 40, 'health': 2219, 'max_health': 2219},
            'visible_objects': [
                {'guid': 'near_mob', 'type_id': 3, 'entry': 5422, 'level': 41, 'rank': 0, 'health': 2000, 'movement': {'position_xyzo': [here[0] + 35.0, here[1], here[2], 0.0]}},
            ],
        }
        self.assertFalse(worker.is_open_search_area(st_near_hostile, here, 1000.0, hostile=hostile, self_guid='9'))
        self.assertEqual(worker.move_chunk_caps('search', worker.P, open_search=False), (12, 18))
        # Approach cap remains 10yd under engage_on_contact_trial
        self.assertEqual(worker.move_chunk_caps('approach', {**worker.P, 'engage_on_contact_trial': True}), (10, 10))

    def test_lv46_fix1_unified_engage_ratio_and_incoming_contact_one_swing_hysteresis(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_lv46_f1', ROOT / 'data/stages/44_48_azshara_valormok.json', char_guid='9')
        worker.P['engage_on_contact_trial'] = True
        # For +4 mob (Lv48 vs Lv44), single_attacker_engage_ratios['4']=0.80 > search_hp_ratio=0.75
        # -> target_engage_min_ratio MUST raise to 0.80 so we never self-lock below defend threshold!
        self.assertAlmostEqual(worker.target_engage_min_ratio(44, 48), 0.80, places=3)
        self.assertAlmostEqual(worker.target_engage_min_ratio(46, 48), 0.75, places=3)

        # incoming_contact_status 1-swing hysteresis (0.08): locked +4 mob at 80% HP, took 1 swing to 74% HP
        # (74% >= 0.80 - 0.08 = 0.72 and > combat_floor) -> stays 'contact' instead of self-fleeing!
        here = [3540.0, -4365.0, 117.0693]
        anchor = [3598.0, -4395.0, 115.33008]
        escape = {'origin': list(here), 'points': [{'x': here[0], 'y': here[1], 'z': here[2]}, {'x': anchor[0], 'y': anchor[1], 'z': anchor[2]}], 'safe_anchor': anchor}
        mob48 = {
            'guid': 'mob_48', 'type_id': 3, 'entry': 6193, 'rank': 0, 'level': 48,
            'health': 2500, 'max_health': 2500,
            'movement': {'position_xyzo': [3542.5, -4365.0, 117.0693, 0.0]},
        }
        st_hit = {
            'self': {'guid': '9', 'level': 44, 'health': 1850, 'max_health': 2500, 'ghost': False, 'in_combat': True},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [mob48],
            'event_log': [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'mob_48', 'target_guid': '9'}}],
        }
        status, ev = worker.incoming_contact_status(st_hit, here, mob48, {'mob_48'}, escape, {6193}, 1000.0, anchor)
        self.assertEqual(status, 'contact')
        self.assertLessEqual(ev['distance'], 5.0)
        # Too low (65% < 72%) still rejects safely!
        st_low = dict(st_hit, self=dict(st_hit['self'], health=1625))
        status_low, _ = worker.incoming_contact_status(st_low, here, mob48, {'mob_48'}, escape, {6193}, 1000.0, anchor)
        self.assertEqual(status_low, 'unsafe incoming state')

    def test_lv46_fix2_fleeing_low_hp_mob_holds_pending_10s_with_one_add_tolerance(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_lv46_f2', ROOT / 'data/stages/44_48_azshara_valormok.json', char_guid='9')
        here = [3540.0, -4365.0, 117.0693]
        anchor = [3598.0, -4395.0, 115.33008]
        escape = {'origin': list(here), 'points': [{'x': here[0], 'y': here[1], 'z': here[2]}, {'x': anchor[0], 'y': anchor[1], 'z': anchor[2]}], 'safe_anchor': anchor}
        flee_mob = {
            'guid': 'mob_flee', 'type_id': 3, 'entry': 6193, 'rank': 0, 'level': 47,
            'health': 350, 'max_health': 2400, 'unit_flags': worker.UNIT_FLAG_FLEEING,
            'movement': {'position_xyzo': [3556.0, -4365.0, 117.0693, 0.0]},
        }
        st_pend = {
            'self': {'guid': '9', 'level': 46, 'health': 1800, 'max_health': 2561, 'ghost': False, 'in_combat': True},
            'transport_poll': {'caught_up': True},
            'errors': [],
            'visible_objects': [flee_mob],
            'event_log': [],
        }
        # 1) At 6.0s elapsed (> normal 2.5s timeout, < 10.0s fleeing timeout) with 70% HP -> holds 'pending'!
        act6, det6 = worker.evaluate_reconcile_incoming_action(
            st_pend, here, escape, self_guid='9', health_floor=760,
            encounter_fn=lambda s, g: True, now_ms=1000.0, elapsed_pending=6.0, pending_timeout=2.5,
            hostile={6193},
        )
        self.assertEqual(act6, 'pending')
        self.assertTrue(det6.get('fleeing_wait'))
        # 2) At 10.1s elapsed -> retreats cleanly
        act10, _ = worker.evaluate_reconcile_incoming_action(
            st_pend, here, escape, self_guid='9', health_floor=760,
            encounter_fn=lambda s, g: True, now_ms=1000.0, elapsed_pending=10.1, pending_timeout=2.5,
            hostile={6193},
        )
        self.assertEqual(act10, 'retreat')
        # 3) 1 ordinary add alongside fleeing mob -> eligible (other_adds=1 <= 1); 2 ordinary adds -> NOT eligible
        add1 = {
            'guid': 'mob_add1', 'type_id': 3, 'entry': 6190, 'rank': 0, 'level': 46,
            'health': 2200, 'max_health': 2200,
            'movement': {'position_xyzo': [3542.0, -4365.0, 117.0693, 0.0]},
        }
        add2 = dict(add1, guid='mob_add2')
        st_one_add = dict(st_pend, visible_objects=[flee_mob, add1], event_log=[{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'mob_add1', 'target_guid': '9'}}])
        ok1, info1 = worker.fleeing_return_wait_eligible(st_one_add, here, self_guid='9', hostile={6190, 6193})
        self.assertTrue(ok1)
        self.assertEqual(info1['other_adds'], 1)
        st_two_adds = dict(st_pend, visible_objects=[flee_mob, add1, add2], event_log=[
            {'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'mob_add1', 'target_guid': '9'}},
            {'sequence': 2, 'kind': 'attack_start', 'attack': {'attacker_guid': 'mob_add2', 'target_guid': '9'}},
        ])
        ok2, _ = worker.fleeing_return_wait_eligible(st_two_adds, here, self_guid='9', hostile={6190, 6193})
        self.assertFalse(ok2)
        # 4) Low self HP (<60%) or elite attacker -> NOT eligible
        st_lowhp = dict(st_pend, self=dict(st_pend['self'], health=1400))
        self.assertFalse(worker.fleeing_return_wait_eligible(st_lowhp, here, self_guid='9', hostile={6193})[0])
        elite_add = dict(add1, rank=1)
        st_elite = dict(st_pend, visible_objects=[flee_mob, elite_add], event_log=[{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'mob_add1', 'target_guid': '9'}}])
        self.assertFalse(worker.fleeing_return_wait_eligible(st_elite, here, self_guid='9', hostile={6190, 6193})[0])

    def test_jadefire_fleeing_is_not_pursued_and_only_lone_caster_gets_extended_step(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_jadefire_step', ROOT / 'data/stages/54_56_felwood_jadefire_south.json', char_guid='9')
        here = [6500., -900., 473.]
        escape = {'origin': here}

        def check(*units, hp=3289):
            state = {'self': {'level': 54, 'health': hp, 'max_health': 3289, 'in_combat': True},
                     'visible_objects': list(units), 'transport_poll': {'caught_up': True},
                     'event_log': [{'kind': 'attack_start', 'attack': {'attacker_guid': u['guid'], 'target_guid': '9'}}
                                   for u in units]}
            return worker.evaluate_reconcile_incoming_action(
                state, here, escape, self_guid='9', health_floor=800,
                encounter_fn=lambda *_: len(units) < 3, now_ms=1000, non_closing_seconds=2,
                hostile={7107, 7111})

        caster = {'guid': 'caster', 'entry': 7111, 'type_id': 3, 'rank': 0, 'level': 54,
                  'health': 1500, 'max_health': 2000, 'movement': {'position_xyzo': [6530., -900., 473., 0.]}}
        fleeing = dict(caster, health=400, unit_flags=worker.UNIT_FLAG_FLEEING)
        melee = dict(caster, guid='melee', entry=7107, movement={'position_xyzo': [6504., -900., 473., 0.]})
        for lv in (52, 53):
            self.assertTrue(worker.candidate_identity(dict(melee, level=lv), player_level=54))
        self.assertFalse(worker.candidate_identity(dict(melee, entry=7108, level=53), player_level=54))
        self.assertFalse(worker.candidate_identity(caster, player_level=54))
        self.assertEqual(check(caster)[0], 'step_in')
        self.assertEqual(check(fleeing, hp=1800)[0], 'wait')
        self.assertEqual(check(dict(fleeing, movement=melee['movement']))[0], 'contact')
        self.assertEqual(check(caster, melee)[1]['unit']['guid'], 'melee')
        self.assertNotEqual(check(caster, dict(melee, movement={'position_xyzo': [6508., -900., 473., 0.]}))[0], 'step_in')
        self.assertEqual(check(caster, melee, dict(melee, guid='third'))[0], 'retreat')

    def test_lv46_fix4_and_fix5_field_leash_cooldown_and_two_resumes_without_kill(self):
        orig = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig)
        worker.configure('fixture_lv46_f45', ROOT / 'data/stages/44_48_azshara_valormok.json', char_guid='9')

        # Fix 4: apply_field_leash_attacker_cooldown cools trigger GUIDs for 75s without blocking active counterattack target
        retry_at = {}
        retry_reasons = {}
        cooled = worker.apply_field_leash_attacker_cooldown(
            retry_at, retry_reasons, {'mob_a', 'mob_b'}, 1000.0, cooldown_seconds=75.0, active_guids={'mob_b'},
        )
        self.assertEqual(cooled, ['mob_a'])
        self.assertAlmostEqual(retry_at['mob_a'], 1075.0, places=2)
        self.assertEqual(retry_reasons['mob_a'], 'field_leash_retreat')
        self.assertNotIn('mob_b', retry_at)

        # Fix 5: can_resume_in_session allows up to 2 consecutive field_leash resumes without a kill (within max_resumes=8)
        base_kw = dict(
            enabled=True,
            field_stop='incoming encounter not eligible for continued combat',
            stop_requested_reason=None,
            kills=11,
            max_kills=260,
            last_resume_kills=11,
            resumes_done=1,
            max_resumes=8,
            remaining_seconds=1800.0,
            min_remaining_seconds=300.0,
            self_state={'level': 46, 'health': 2561, 'ghost': False},
            has_valid_escape=True,
            has_corridor=True,
            allow_zero_kill_first_resume=True,
            max_resumes_without_kill=2,
        )
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'resumes_without_kill': 1}), (True, 'eligible'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'resumes_without_kill': 2}), (False, 'no_kill_since_last_resume'))
        self.assertEqual(worker.can_resume_in_session(**{**base_kw, 'resumes_done': 8, 'resumes_without_kill': 0, 'kills': 20}), (False, 'max_resumes_reached'))


if __name__ == '__main__':
    unittest.main()
