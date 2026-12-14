import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import leveling_bootstrap as bootstrap
from agent_wow_session_supervisor import settle
from agent_wow_spawn_patrol import SpawnPatrolMemory
from efficiency_session import player_progress
from leveling_chain import inspect_status, preflight_stage


class BootstrapTests(unittest.TestCase):
    manifest = json.loads(bootstrap.MANIFEST.read_text(encoding='utf-8'))

    def character(self, **overrides):
        return {'char_guid': '42', 'level': 12, 'xp': 25, 'race': 2, 'class_id': 1,
                'map': 1, 'health': 300, 'flags': 32, 'online': 0, 'durability_ratio': .9,
                'position': self.manifest['farwatch']['anchor'], **overrides}

    def plan(self, **overrides):
        return bootstrap.plan_route(self.manifest, self.character(**overrides), char_guid=42)

    def test_quest_snapshots_distinguish_unavailable_active_ready_and_rewarded(self):
        quests = {q['quest']: q for q in self.manifest['starter_quests']}

        def action(id_, level, saved):
            return bootstrap.quest_checkpoint(quests[id_], level, saved)['next_action']

        self.assertEqual(action(789, 3, None), 'saved_status_unavailable')
        self.assertEqual(action(789, 3, {}), 'wait_for_prerequisite')
        self.assertEqual(action(789, 3, {788: {'status': 1}}), 'wait_for_prerequisite')
        self.assertEqual(action(789, 3, {788: {'status': -1}}), 'verify_giver_menu_live')
        self.assertEqual(action(789, 3, {789: {'status': -1}}), 'done')
        self.assertEqual(action(794, 4, {794: {'status': 3}}), 'review_before_objective')
        self.assertEqual(action(794, 4, {794: {'status': 1}}), 'verify_turn_in_live')
        self.assertEqual(action(794, 5, {794: {'status': 3}}), 'resume_objective')
        self.assertEqual(action(794, 5, {794: {'status': 5}}), 'reconcile_saved_status')
        self.assertEqual(action(794, 5, {}), 'wait_for_prerequisite')
        self.assertEqual(action(794, 5, {792: {'status': -1}}), 'verify_giver_menu_live')
        self.assertEqual(action(840, 9, {}), 'wait_for_level')

    def test_blocks_bad_character_or_unavailable_band(self):
        for overrides, reason in [
            ({'char_guid': '9'}, 'netprobe_reference_character'),
            ({'char_guid': '43'}, 'snapshot_guid_mismatch'),
            ({'race': 1}, 'character_race_mismatch:1!=2'),
            ({'class_id': 8}, 'character_class_id_mismatch:8!=1'),
            ({'map': 0}, 'bootstrap_requires_kalimdor'),
            ({'online': 1}, 'character_not_confirmed_offline'),
            ({'flags': 16}, 'character_not_ready'),
            ({'health': 279}, 'below_stage_health_minimum'),
            ({'durability_ratio': .79}, 'below_stage_durability_minimum'),
            ({'durability_ratio': float('nan')}, 'character_snapshot_incomplete'),
            ({'position': None}, 'character_snapshot_incomplete'),
            ({'position': [0, 0, 0]}, 'reviewed_anchor_required'),
            ({'level': 19}, 'outside_bootstrap_levels_1_to_18'),
        ]:
            with self.subTest(overrides=overrides):
                plan = self.plan(**overrides)
                self.assertIn(reason, plan['blockers'])
                self.assertIsNone(plan['short_window'])
        synthetic = {**self.manifest, 'bands': [{'from': 1, 'to': 5, 'status': 'needs_executor'}]}
        self.assertIn('needs_executor', bootstrap.plan_route(synthetic, self.character(level=1), char_guid=42)['blockers'])

    def test_farwatch_runs_one_window_through_existing_preflight(self):
        plan = self.plan()
        stage = bootstrap.ROOT / plan['stage']
        db = self.character()
        pre = preflight_stage(stage, char_guid='42', db_fn=lambda _: db, ps_fn=list,
                              check_runtime_bins=False, check_locks=False)
        self.assertTrue(pre['ready'], pre['blockers'])
        wrong = preflight_stage(stage, char_guid='42', db_fn=lambda _: self.character(char_guid='9'),
                                ps_fn=list, check_runtime_bins=False, check_locks=False)
        self.assertIn('db_character_guid_mismatch:9!=42', wrong['blockers'])
        plan['short_window'] = bootstrap.smoke_window(plan, pre, {})
        cmd = bootstrap.smoke_command(plan, 'bootstrap_g42_trial')
        for flag, value in (('--start-level', '12'), ('--stop-level', '13'), ('--char-guid', '42'),
                            ('--max-segments', '1'), ('--max-auto-corpse-recoveries', '0'),
                            ('--field-seconds', '600'), ('--max-kills', '15')):
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertIn('--no-bounds-expansion', cmd)
        self.assertNotIn('--spawn-memory-file', cmd)

    def test_recheck_rejects_new_progress_or_busy_owner(self):
        for latest, owner, locked, reason in (
            (self.character(xp=26), {}, False, 'snapshot_identity_or_progress_changed'),
            (self.character(online=1), {}, False, 'second_snapshot_not_confirmed_offline'),
            (self.character(), {'worker_alive': True}, False, 'active_or_armed_chain'),
            (self.character(), {}, True, 'active_or_armed_chain'),
        ):
            with self.subTest(reason=reason):
                plan = self.plan()
                self.assertIsNone(bootstrap.smoke_window(plan, {'ready': True, 'db': latest}, owner,
                                                         chain_locked=locked))
                self.assertIn(reason, plan['blockers'])

    def test_stop_marker_is_visible_without_a_previous_chain(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            marker = path / 'stop'
            marker.touch()
            with patch('leveling_chain.chain_stop_after_segment_path', return_value=marker):
                self.assertTrue(inspect_status('42', path / 'missing.json')['stop_after_segment_armed'])

    def test_all_bootstrap_bands_1_to_18_plan_and_preflight_cleanly(self):
        cases = [
            (1, 5, '01_05_durotar_valley_of_trials', 80, True),
            (5, 9, '05_09_durotar_razorhill_south', 130, True),
            (9, 12, '09_12_durotar_farwatch_east', 200, True),
            (12, 13, '12_13_barrens_farwatch', 300, False),
            (13, 15, '13_15_barrens_kurall_north', 300, True),
            (15, 18, '15_18_barrens_kurall_south', 350, True),
            (18, 19, '18_19_barrens_ne', 400, True),
        ]
        for lv, stop_lv, sid, hp, has_mem in cases:
            with self.subTest(stage=sid):
                stage_path = bootstrap.ROOT / f'data/stages/{sid}.json'
                stage = json.loads(stage_path.read_text(encoding='utf-8'))
                db = self.character(level=lv, health=hp, position=stage['base']['login_anchor'])
                plan = bootstrap.plan_route(self.manifest, db, char_guid=42)
                self.assertEqual(plan['blockers'], [])
                self.assertEqual(plan['stage'], f'data/stages/{sid}.json')
                pre = preflight_stage(stage_path, char_guid='42', db_fn=lambda _: db, ps_fn=list,
                                      check_runtime_bins=False, check_locks=False)
                self.assertTrue(pre['ready'], pre['blockers'])
                plan['short_window'] = bootstrap.smoke_window(plan, pre, {})
                if has_mem:
                    self.assertEqual(plan['short_window']['spawn_memory'],
                                     f'.cache/bootstrap_guid42_{sid}_spawns.json')
                else:
                    self.assertIsNone(plan['short_window']['spawn_memory'])
                cmd = bootstrap.smoke_command(plan, f'bootstrap_g42_{sid[:5]}')
                self.assertEqual(cmd[cmd.index('--start-level') + 1], str(lv))
                self.assertEqual(cmd[cmd.index('--stop-level') + 1], str(stop_lv))

    def test_seed_retains_geometry_but_never_shares_character_history(self):
        stage_path = bootstrap.ROOT / 'data/stages/18_19_barrens_ne.json'
        stage = json.loads(stage_path.read_text(encoding='utf-8'))
        seed = bootstrap.ROOT / stage['spawn_memory_file']
        original = seed.read_bytes()
        raw = json.loads(original)
        with TemporaryDirectory() as directory:
            targets = []
            for guid in ('42', '43'):
                db = self.character(char_guid=guid, level=18, health=550, position=stage['base']['login_anchor'])
                plan = bootstrap.plan_route(self.manifest, db)
                window = bootstrap.smoke_window(plan, {'ready': True, 'db': db}, {})
                target = Path(directory) / window['spawn_memory']
                targets.append(target)
                bootstrap.ensure_spawn_seed(seed, target)
                memory = SpawnPatrolMemory.from_dict(json.loads(target.read_text(encoding='utf-8')))
                self.assertEqual(memory.spots[0]['pos'], raw['spots'][0]['pos'])
                self.assertTrue(all(s['last_guid'] is None and s['kills'] == 0 for s in memory.spots))
            self.assertNotEqual(*targets)
            targets[0].write_text('existing character history', encoding='utf-8')
            bootstrap.ensure_spawn_seed(seed, targets[0])
            self.assertEqual(targets[0].read_text(encoding='utf-8'), 'existing character history')
        self.assertEqual(seed.read_bytes(), original)

    def test_progress_uses_only_current_identity_and_does_not_invent_xp(self):
        events = [{'guid': '9', 'fields': {'634': 900, '635': 1000}},
                  {'guid': 42, 'fields': {'634': 25, '635': 1800}},
                  {'guid': '42', 'fields': {'634': 48}}]
        me = {'level': 12, 'health': 300, 'max_health': 300, 'in_combat': False, 'ghost': False}
        for guid, xp, cap in [('9', 900, 1000), ('42', 48, 1800), ('43', None, None), (None, None, None)]:
            progress = player_progress({'self': {**me, 'guid': guid}, 'event_log': events})
            self.assertEqual((progress['xp'], progress['next_xp']), (xp, cap))

    def test_settle_tracks_only_attackers_of_actual_character(self):
        me = {'guid': '42', 'in_combat': True, 'ghost': False, 'health': 300}
        before = {'self': me, 'visible_objects': [
            {'guid': 'old', 'type_id': 3, 'health': 40, 'movement': {'victim_guid': '9'}},
            {'guid': 'own', 'type_id': 3, 'health': 40, 'movement': {'victim_guid': 42}}]}
        after = {'self': {**me, 'in_combat': False}}
        with patch('agent_wow_session_supervisor.estimated_position', return_value=([2, 0, 0], 'test')), \
             patch('agent_wow_session_supervisor.fight', return_value=({'outcome': 'dead'}, after)) as fight:
            result, _ = settle(Mock(), Mock(return_value=before), [0, 0, 0], lambda: 0)
        self.assertEqual(fight.call_args.args[2], 'own')
        self.assertTrue(result['safe_to_logout'])

    @unittest.skipUnless(bootstrap.os.name != 'nt', 'rectangle worker requires WSL/Linux')
    def test_danger_paths_are_scoped_to_guid_and_stage(self):
        from agent_wow_rectangle_worker import stage_danger_path

        cache = Path('.cache')
        plan = {'stage_id': '12_13_barrens_farwatch'}
        self.assertNotEqual(stage_danger_path(plan, 42, cache), stage_danger_path(plan, 43, cache))
        self.assertNotEqual(stage_danger_path(plan, 42, cache), stage_danger_path({}, 42, cache))
        self.assertEqual(stage_danger_path({}, 9, cache), cache / 'level18_danger_ledger.json')


if __name__ == '__main__':
    unittest.main()
