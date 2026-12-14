"""Unit tests for configurable food_target_count / food_min_trigger_count across CLI, chain, worker, town_service, and validate_stages."""
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import agent_wow_consumables as cons
import agent_wow_town_service as town
import leveling_chain as lc
import leveling_ops as ops
import leveling_postcheck as pc
import leveling_rectangle as lr


def _make_args(**overrides):
    base = dict(
        stage_id=None,
        start_level=None,
        stop_level=None,
        engage_on_contact_trial=False,
        bounded_add_trial=False,
        contact_benchmark_10m=False,
        field_seconds=None,
        max_kills=None,
        skip_gray_mobs=False,
        dynamic_patrol=False,
        patrol_min_spots=None,
        spot_radius=None,
        attack_radius=None,
        spawn_memory_file=None,
        warrior_combat=False,
        auto_loot=False,
        no_auto_loot=False,
        auto_town_service=False,
        no_auto_town_service=False,
        bag_full_policy=None,
        no_in_session_resume=False,
        max_session_resumes=None,
        no_stage_defaults=False,
        no_bounds_expansion=False,
        expand_all_bounds=False,
        bounds_expansion_dry_seconds=None,
        enable_consumables=False,
        disable_consumables=False,
        food_target_count=None,
        food_min_trigger_count=None,
    )
    base.update(overrides)
    return types.SimpleNamespace(**base)


def _state_with_food(count, *, entry=8952, coinage=500000):
    me_fields = {'1170': coinage}
    items = []
    rem = int(count)
    slot = 23
    idx = 1
    while rem > 0:
        stack = min(20, rem)
        ig = 500000 + idx
        me_fields[str(324 + 2 * slot)] = ig & 0xFFFFFFFF
        me_fields[str(324 + 2 * slot + 1)] = (ig >> 32) & 0xFFFFFFFF
        items.append({
            'guid': str(ig),
            'type_id': 1,
            'entry': entry,
            'owner_guid': '9',
            'stack_transmitted': True,
            'stack_count': stack,
        })
        rem -= stack
        slot += 1
        idx += 1
    return {
        'self': {
            'guid': '9',
            'level': 50,
            'class_id': 1,
            'bytes0': 1 << 8,
            'health': 3200,
            'max_health': 3200,
            'powers': [0, 0, 0, 0, 0, 0, 0],
            'max_powers': [0, 0, 0, 0, 0, 0, 0],
            'mana': 0,
            'max_mana': 0,
            'ghost': False,
            'in_combat': False,
        },
        'visible_objects': items,
        'event_log': [{'kind': 3, 'guid': '9', 'fields': me_fields}],
    }


class FoodResupplyConfigTests(unittest.TestCase):
    def test_default_food_min_trigger_count_formula_and_validation(self):
        self.assertEqual(cons.default_food_min_trigger_count(0), 0)
        self.assertEqual(cons.default_food_min_trigger_count(1), 1)
        self.assertEqual(cons.default_food_min_trigger_count(10), 7)
        self.assertEqual(cons.default_food_min_trigger_count(20), 15)
        self.assertEqual(cons.default_food_min_trigger_count(40), 30)
        self.assertEqual(cons.default_food_min_trigger_count(100), 80)
        self.assertEqual(cons.default_food_min_trigger_count(160), 140)
        self.assertEqual(cons.default_food_min_trigger_count(200), 180)
        for bad in (-1, True, False, '160', 12.5):
            with self.assertRaises(ValueError):
                cons.default_food_min_trigger_count(bad)

    def test_apply_food_resupply_overrides_linkage_and_immutability(self):
        raw_low = {
            'enabled': True,
            'resupply': {'enabled': True, 'food_target_count': 100, 'food_min_trigger_count': 25},
        }
        # Only target passed -> lifts low trigger 25 -> 140 without mutating raw_low
        out1 = cons.apply_food_resupply_overrides(raw_low, food_target_count=160)
        self.assertEqual(out1['resupply']['food_target_count'], 160)
        self.assertEqual(out1['resupply']['food_min_trigger_count'], 140)
        self.assertEqual(raw_low['resupply']['food_target_count'], 100)
        self.assertEqual(raw_low['resupply']['food_min_trigger_count'], 25)

        # Target increased from 160/140 -> 200 lifts trigger to 180
        raw_hi = {
            'enabled': True,
            'resupply': {'enabled': True, 'food_target_count': 160, 'food_min_trigger_count': 140},
        }
        out2 = cons.apply_food_resupply_overrides(raw_hi, food_target_count=200)
        self.assertEqual(out2['resupply']['food_target_count'], 200)
        self.assertEqual(out2['resupply']['food_min_trigger_count'], 180)

        # Target lowered below old min_trigger (140 -> target 100) -> clamps to linked 80 (<= 100)
        out3 = cons.apply_food_resupply_overrides(raw_hi, food_target_count=100)
        self.assertEqual(out3['resupply']['food_target_count'], 100)
        self.assertEqual(out3['resupply']['food_min_trigger_count'], 80)

        # Target 0 -> linked min_trigger 0
        out_zero = cons.apply_food_resupply_overrides(raw_hi, food_target_count=0)
        self.assertEqual(out_zero['resupply']['food_target_count'], 0)
        self.assertEqual(out_zero['resupply']['food_min_trigger_count'], 0)

        # Stricter existing min_trigger <= target is preserved
        raw_strict = {'enabled': True, 'resupply': {'enabled': True, 'food_target_count': 160, 'food_min_trigger_count': 155}}
        out_strict = cons.apply_food_resupply_overrides(raw_strict, food_target_count=160)
        self.assertEqual(out_strict['resupply']['food_min_trigger_count'], 155)

        # Explicit target + min_trigger
        out_both = cons.apply_food_resupply_overrides(raw_hi, food_target_count=200, food_min_trigger_count=120)
        self.assertEqual(out_both['resupply']['food_target_count'], 200)
        self.assertEqual(out_both['resupply']['food_min_trigger_count'], 120)

        # Explicit min_trigger only (<= existing target)
        out_min_only = cons.apply_food_resupply_overrides(raw_hi, food_min_trigger_count=100)
        self.assertEqual(out_min_only['resupply']['food_target_count'], 160)
        self.assertEqual(out_min_only['resupply']['food_min_trigger_count'], 100)

        # Invalid combinations raise ValueError
        with self.assertRaises(ValueError):
            cons.apply_food_resupply_overrides(raw_hi, food_target_count=100, food_min_trigger_count=120)
        with self.assertRaises(ValueError):
            cons.apply_food_resupply_overrides(raw_hi, food_min_trigger_count=180)
        with self.assertRaises(ValueError):
            cons.apply_food_resupply_overrides(raw_hi, food_target_count=-10)
        with self.assertRaises(ValueError):
            cons.apply_food_resupply_overrides(raw_hi, food_min_trigger_count=-1)

    def test_leveling_rectangle_apply_runtime_options_food_overrides(self):
        spec = {
            'field_seconds': 14400,
            'max_kills': 600,
            'short_step_approach': True,
            'reviewed_contact': True,
            'bag_full_policy': 'xp',
            'default_flags': {'engage_on_contact_trial': True, 'auto_town_service': True},
            'consumables': {
                'enabled': True,
                'resupply': {'enabled': True, 'food_target_count': 160, 'food_min_trigger_count': 140},
            },
        }
        p1 = dict(spec)
        lr.apply_runtime_options(spec, p1, _make_args(food_target_count=200))
        eff1 = cons.resolve_consumables_config(p1['consumables'])
        self.assertEqual(eff1['resupply']['food_target_count'], 200)
        self.assertEqual(eff1['resupply']['food_min_trigger_count'], 180)
        # Original spec untouched
        self.assertEqual(spec['consumables']['resupply']['food_target_count'], 160)
        self.assertEqual(spec['consumables']['resupply']['food_min_trigger_count'], 140)

        p2 = dict(spec)
        lr.apply_runtime_options(spec, p2, _make_args(food_target_count=120, food_min_trigger_count=100))
        eff2 = cons.resolve_consumables_config(p2['consumables'])
        self.assertEqual(eff2['resupply']['food_target_count'], 120)
        self.assertEqual(eff2['resupply']['food_min_trigger_count'], 100)

        with self.assertRaises(ValueError):
            lr.apply_runtime_options(spec, dict(spec), _make_args(food_target_count=80, food_min_trigger_count=100))

    def test_default_launch_segment_and_town_service_forward_food_flags(self):
        captured = []

        def fake_run(cmd, **kw):
            captured.append(list(cmd))
            return types.SimpleNamespace(returncode=0, stdout='{"pid": 1234}', stderr='')

        with mock.patch.object(lc.subprocess, 'run', side_effect=fake_run):
            lc.default_launch_segment(
                'data/stages/48_51_azshara_bearshead_ne.json',
                'test_run_s1',
                char_guid='9',
                food_target_count=200,
                food_min_trigger_count=180,
            )
            lc.default_town_service(
                'data/stages/48_51_azshara_bearshead_ne.json',
                'test_town_s1',
                char_guid='9',
                food_target_count=200,
                food_min_trigger_count=180,
            )

        self.assertEqual(len(captured), 2)
        launch_cmd, town_cmd = captured
        self.assertIn('--food-target-count', launch_cmd)
        self.assertEqual(launch_cmd[launch_cmd.index('--food-target-count') + 1], '200')
        self.assertIn('--food-min-trigger-count', launch_cmd)
        self.assertEqual(launch_cmd[launch_cmd.index('--food-min-trigger-count') + 1], '180')

        self.assertIn('--food-target-count', town_cmd)
        self.assertEqual(town_cmd[town_cmd.index('--food-target-count') + 1], '200')
        self.assertIn('--food-min-trigger-count', town_cmd)
        self.assertEqual(town_cmd[town_cmd.index('--food-min-trigger-count') + 1], '180')

    def test_chain_supervisor_validates_and_forwards_food_counts(self):
        plan_path = ROOT / 'data/stages/48_51_azshara_bearshead_ne.json'
        anchor = json.loads(plan_path.read_text(encoding='utf-8'))['base']['login_anchor']

        # Invalid min > target rejected immediately in ChainSupervisor.__init__
        with self.assertRaises(ValueError):
            lc.ChainSupervisor(plan_path, char_guid='9', food_target_count=100, food_min_trigger_count=120)
        with self.assertRaises(ValueError):
            lc.ChainSupervisor(plan_path, char_guid='9', food_target_count=-5)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            launches = []
            seg_idx = [0]

            def fake_launch(plan, run_id, **kw):
                launches.append((run_id, dict(kw)))
                seg_idx[0] += 1
                return {'pid': 8800 + seg_idx[0], 'run': run_id}

            def fake_db(_guid):
                return {
                    'epoch': 1000.0 + seg_idx[0] * 100,
                    'level': 51 if seg_idx[0] >= 1 else 50,
                    'xp': 120 if seg_idx[0] >= 1 else 95957,
                    'health': 3200,
                    'online': 0,
                    'flags': 0,
                    'durability_ratio': 1.0,
                    'position': list(anchor),
                }

            def fake_read_report(path):
                return {
                    'run': path.stem.removeprefix('trial_'),
                    'started': 1000.0, 'field_start': 1010.0, 'field_end': 1070.0, 'finished': 1090.0,
                    'safe65': True, 'field_stop': 'stop_level_reached', 'kills': 15,
                    'session_ending': {'closed_after': 'logout', 'transport_closed': True},
                    'initial': {'level': 50, 'xp': 95957}, 'final': {'level': 51, 'xp': 120},
                }

            def fake_postcheck(report_path, **kw):
                rep = fake_read_report(Path(report_path))
                db = fake_db('9')
                spec = json.loads(plan_path.read_text(encoding='utf-8'))
                verdict = pc.evaluate_postcheck(rep, spec=spec, db=db, active_processes=[])
                return {
                    'run_id': rep['run'],
                    'summary': {
                        'kills': 15, 'xp_net': 25000, 'level_start': 50, 'level_end': 51,
                        'field_stop': 'stop_level_reached', 'field_s': 60.0, 'wall_s': 90.0,
                    },
                    'verdict': verdict,
                    'db': db,
                }

            # Only food_target_count=200 passed -> linked food_min_trigger_count=180 forwarded too
            sup = lc.ChainSupervisor(
                plan_path,
                char_guid='9',
                stop_level=51,
                run_prefix='test_food_fwd',
                max_segments=2,
                food_target_count=200,
                poll_seconds=0.05,
                cooldown_seconds=0.0,
                skip_packet_audit=True,
                results_dir=td_path,
                state_file=td_path / 'state.json',
                stop_after_segment_file=td_path / 'stop.json',
                journal_file=td_path / 'journal.jsonl',
                launch_fn=fake_launch,
                postcheck_fn=fake_postcheck,
                db_fn=fake_db,
                ps_fn=lambda: [],
                pid_alive_fn=lambda _pid, expected_token=None: False,
                pid_token_fn=lambda pid: f'tok_{pid}',
                hash_fn=lambda _plan_path=None: {'scripts/leveling_chain.py': 'abc'},
                read_report_fn=fake_read_report,
                sleep_fn=lambda _s: None,
                check_runtime_bins=False,
                check_locks=False,
            )
            state = sup.run()
            self.assertEqual(state['state'], 'done')
            self.assertEqual(len(launches), 1)
            self.assertEqual(launches[0][1].get('food_target_count'), 200)
            self.assertEqual(launches[0][1].get('food_min_trigger_count'), 180)

    def test_needs_consumables_resupply_honors_160_140_thresholds(self):
        catalog = {
            8952: {
                'entry': 8952,
                'name': 'Roasted Quail',
                'kind': 'food',
                'spell_id': 1131,
                'required_level': 45,
                'hp_per_sec': 71.6,
                'stackable': 20,
            },
        }
        cfg = cons.resolve_consumables_config({
            'enabled': True,
            'resupply': {'enabled': True, 'food_target_count': 160, 'food_min_trigger_count': 140},
        })
        need_low, det_low = town.needs_consumables_resupply(_state_with_food(135), '9', cfg, catalog)
        self.assertTrue(need_low)
        self.assertEqual(det_low['food_count'], 135)
        self.assertEqual(det_low['food_target'], 160)
        self.assertEqual(det_low['food_min_trigger'], 140)

        need_ok, det_ok = town.needs_consumables_resupply(_state_with_food(140), '9', cfg, catalog)
        self.assertFalse(need_ok)
        self.assertEqual(det_ok['food_count'], 140)
        self.assertEqual(det_ok['food_target'], 160)
        self.assertEqual(det_ok['food_min_trigger'], 140)

    def test_validate_stages_checks_food_resupply_counts(self):
        anchor = [3598.0, -4395.0, 115.33]
        goal = [3848.0, -5145.0, 135.76]

        def _run_val(resupply_block):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                (root / 'data/stages').mkdir(parents=True)
                (root / 'data/leveling_stages.json').write_text(
                    json.dumps({'version': 1, 'stages': [{'from': 1, 'to': 60, 'status': 'trial', 'evidence': []}]}),
                    encoding='utf-8',
                )
                stage = {
                    'stage_id': 'test_food_val',
                    'start_level': 48,
                    'stop_level': 51,
                    'bounds': [3800, 3900, -5200, -5000],
                    'base': {
                        'login_anchor': anchor,
                        'out': [anchor, goal],
                        'back': [goal, anchor],
                    },
                    'consumables': {
                        'enabled': True,
                        'resupply': resupply_block,
                    },
                }
                (root / 'data/stages/test_food_val.json').write_text(json.dumps(stage), encoding='utf-8')
                return ops.validate_stages(root=root)

        res_ok = _run_val({'enabled': True, 'food_target_count': 160, 'food_min_trigger_count': 140})
        self.assertTrue(res_ok['ok'], res_ok['issues'])

        res_gt = _run_val({'enabled': True, 'food_target_count': 100, 'food_min_trigger_count': 120})
        self.assertFalse(res_gt['ok'])
        self.assertIn('must be <= food_target_count', '\n'.join(res_gt['issues']))

        res_neg = _run_val({'enabled': True, 'food_target_count': -10, 'food_min_trigger_count': 0})
        self.assertFalse(res_neg['ok'])
        self.assertIn('food_target_count must be a non-negative integer', '\n'.join(res_neg['issues']))

        res_bool = _run_val({'enabled': True, 'food_target_count': True, 'food_min_trigger_count': 10})
        self.assertFalse(res_bool['ok'])
        self.assertIn('food_target_count must be a non-negative integer', '\n'.join(res_bool['issues']))

        res_neg_min = _run_val({'enabled': True, 'food_target_count': 100, 'food_min_trigger_count': -1})
        self.assertFalse(res_neg_min['ok'])
        self.assertIn('food_min_trigger_count must be a non-negative integer', '\n'.join(res_neg_min['issues']))

    def test_bearshead_stage_config_and_cli_rejection_and_worker_trial_config(self):
        import subprocess

        stage_path = ROOT / 'data/stages/48_51_azshara_bearshead_ne.json'
        spec = json.loads(stage_path.read_text(encoding='utf-8'))
        self.assertEqual(spec['field_seconds'], 14400)
        self.assertEqual(spec['max_kills'], 600)
        self.assertEqual(spec['bag_full_policy'], 'xp')
        self.assertEqual(spec['town_service']['sell_profile'], 'aggressive_leveling_full')
        self.assertEqual(spec['consumables']['resupply']['food_target_count'], 160)
        self.assertEqual(spec['consumables']['resupply']['food_min_trigger_count'], 140)

        worker_src = (ROOT / 'scripts/agent_wow_rectangle_worker.py').read_text(encoding='utf-8')
        self.assertIn("'food_target_count':int(resupply_cfg.get('food_target_count',0))", worker_src)
        self.assertIn("'food_min_trigger_count':int(resupply_cfg.get('food_min_trigger_count',0))", worker_src)

        bad_chain = subprocess.run(
            [
                sys.executable, '-B', str(ROOT / 'scripts/leveling_chain.py'),
                'run', str(stage_path), '--dry-run',
                '--food-target-count', '100', '--food-min-trigger-count', '120',
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(bad_chain.returncode, 0)
        self.assertIn('must be <= food_target_count', bad_chain.stderr)

        bad_rect = subprocess.run(
            [
                sys.executable, '-B', str(ROOT / 'scripts/leveling_rectangle.py'),
                'start', str(stage_path), 'dummy_run',
                '--food-target-count', '80', '--food-min-trigger-count', '100',
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(bad_rect.returncode, 0)
        self.assertIn('must be <= food_target_count', bad_rect.stderr)


if __name__ == '__main__':
    unittest.main()
