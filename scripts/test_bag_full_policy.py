"""Unit tests for configurable bag_full_policy ('xp' vs 'economy') across worker, CLI, chain, postcheck, and stage validation."""
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import agent_wow_rectangle_worker as worker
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
    )
    base.update(overrides)
    return types.SimpleNamespace(**base)


def _safe_state(in_combat=False, ghost=False, health=2800, attackers=None):
    visible = []
    event_log = []
    for ag in (attackers or []):
        visible.append({
            'guid': str(ag),
            'type_id': 3,
            'health': 1000,
            'target_guid': '9',
            'in_combat': True,
        })
        event_log.append({
            'kind': 'attack_start',
            'attack': {'attacker_guid': str(ag), 'target_guid': '9'},
        })
    return {
        'self': {
            'guid': '9',
            'health': health,
            'max_health': 3000,
            'ghost': ghost,
            'in_combat': in_combat,
        },
        'visible_objects': visible,
        'event_log': event_log,
    }


class BagFullPolicyTests(unittest.TestCase):
    def test_resolve_bag_full_policy_defaults_and_validation(self):
        self.assertEqual(worker.resolve_bag_full_policy({}), 'xp')
        self.assertEqual(worker.resolve_bag_full_policy({'bag_full_policy': 'xp'}), 'xp')
        self.assertEqual(worker.resolve_bag_full_policy({'bag_full_policy': 'ECONOMY'}), 'economy')
        self.assertEqual(
            worker.resolve_bag_full_policy({'default_flags': {'bag_full_policy': 'economy'}}),
            'economy',
        )
        # Top-level bag_full_policy takes precedence over default_flags fallback
        self.assertEqual(
            worker.resolve_bag_full_policy({
                'bag_full_policy': 'xp',
                'default_flags': {'bag_full_policy': 'economy'},
            }),
            'xp',
        )
        with self.assertRaises(ValueError):
            worker.resolve_bag_full_policy({'bag_full_policy': 'greed'})

    def test_should_trigger_bag_full_economy_return_xp_vs_economy(self):
        base_spec = {
            'auto_town_service': True,
            'town_service': {'vendor_entry': 8508, 'sell_profile': 'aggressive_leveling_full'},
        }
        # 1) Default / explicit 'xp' policy: never triggers early town return when bags are full
        ok_xp, det_xp = worker.should_trigger_bag_full_economy_return(
            dict(base_spec, bag_full_policy='xp'),
            bags_full=True,
            state=_safe_state(),
            self_guid='9',
        )
        self.assertFalse(ok_xp)
        self.assertEqual(det_xp['policy'], 'xp')
        self.assertEqual(det_xp['reason'], 'policy_xp_keep_hunting')

        # 2) 'economy' policy with bags NOT full -> do not return
        ok_not_full, det_nf = worker.should_trigger_bag_full_economy_return(
            dict(base_spec, bag_full_policy='economy'),
            bags_full=False,
            state=_safe_state(),
            self_guid='9',
        )
        self.assertFalse(ok_not_full)
        self.assertEqual(det_nf['reason'], 'bags_not_full')

        # 3) 'economy' policy with bags full & safe out-of-combat -> trigger retryable return
        ok_eco, det_eco = worker.should_trigger_bag_full_economy_return(
            dict(base_spec, bag_full_policy='economy'),
            bags_full=True,
            state=_safe_state(in_combat=False),
            self_guid='9',
        )
        self.assertTrue(ok_eco)
        self.assertEqual(det_eco['policy'], 'economy')
        self.assertEqual(det_eco['reason'], 'bag_full_economy_return')

        # 4) 'economy' policy while still in combat or targeted by an attacker -> wait until safe
        ok_combat, det_c = worker.should_trigger_bag_full_economy_return(
            dict(base_spec, bag_full_policy='economy'),
            bags_full=True,
            state=_safe_state(in_combat=True),
            self_guid='9',
        )
        self.assertFalse(ok_combat)
        self.assertEqual(det_c['reason'], 'not_safe_out_of_combat')

        ok_atk, det_atk = worker.should_trigger_bag_full_economy_return(
            dict(base_spec, bag_full_policy='economy'),
            bags_full=True,
            state=_safe_state(in_combat=False, attackers=['77701']),
            self_guid='9',
        )
        self.assertFalse(ok_atk)
        self.assertEqual(det_atk['reason'], 'not_safe_out_of_combat')
        self.assertEqual(det_atk['attackers'], ['77701'])

        # 5) 'economy' policy without auto_town_service enabled -> disabled
        ok_no_town, det_nt = worker.should_trigger_bag_full_economy_return(
            {'bag_full_policy': 'economy', 'auto_town_service': False, 'town_service': {'vendor_entry': 8508}},
            bags_full=True,
            state=_safe_state(),
            self_guid='9',
        )
        self.assertFalse(ok_no_town)
        self.assertEqual(det_nt['reason'], 'town_service_disabled')

        # 6) stop_requested takes precedence
        ok_stop, det_stop = worker.should_trigger_bag_full_economy_return(
            dict(base_spec, bag_full_policy='economy'),
            bags_full=True,
            state=_safe_state(),
            self_guid='9',
            stop_requested_reason='graceful_stop_signal:SIGINT',
        )
        self.assertFalse(ok_stop)
        self.assertEqual(det_stop['reason'], 'stop_requested')

    def test_apply_runtime_options_stage_and_cli_override(self):
        spec = {
            'field_seconds': 3600,
            'max_kills': 260,
            'short_step_approach': True,
            'reviewed_contact': True,
            'bag_full_policy': 'xp',
            'default_flags': {
                'engage_on_contact_trial': True,
                'auto_loot': True,
                'auto_town_service': True,
            },
        }
        # Default stage value -> 'xp'
        p1 = dict(spec)
        lr.apply_runtime_options(spec, p1, _make_args())
        self.assertEqual(p1['bag_full_policy'], 'xp')

        # CLI override -> 'economy'
        p2 = dict(spec)
        lr.apply_runtime_options(spec, p2, _make_args(bag_full_policy='economy'))
        self.assertEqual(p2['bag_full_policy'], 'economy')

        # Stage economy overridden back to 'xp' via CLI
        spec_eco = dict(spec, bag_full_policy='economy')
        p3 = dict(spec_eco)
        lr.apply_runtime_options(spec_eco, p3, _make_args(bag_full_policy='xp'))
        self.assertEqual(p3['bag_full_policy'], 'xp')

        # Unspecified stage defaults to 'xp'
        spec_unset = {k: v for k, v in spec.items() if k != 'bag_full_policy'}
        p4 = dict(spec_unset)
        lr.apply_runtime_options(spec_unset, p4, _make_args())
        self.assertEqual(p4['bag_full_policy'], 'xp')

        # Invalid CLI/stage value rejected
        with self.assertRaises(ValueError):
            lr.apply_runtime_options(spec, dict(spec), _make_args(bag_full_policy='invalid'))

    def test_azshara_stage_config_explicit_xp_and_preserves_town_service(self):
        stage_path = ROOT / 'data/stages/48_51_azshara_bearshead_ne.json'
        spec = json.loads(stage_path.read_text(encoding='utf-8'))
        self.assertEqual(spec.get('bag_full_policy'), 'xp')
        self.assertEqual(worker.resolve_bag_full_policy(spec), 'xp')
        self.assertTrue(spec['default_flags']['auto_loot'])
        self.assertTrue(spec['default_flags']['auto_town_service'])
        self.assertEqual(spec['town_service']['sell_profile'], 'aggressive_leveling_full')
        self.assertEqual(spec['town_service']['supply_vendor']['food_item_id'], 8952)
        self.assertTrue(spec['consumables']['enabled'])
        self.assertTrue(spec['consumables']['resupply']['enabled'])
        self.assertEqual(spec['field_seconds'], 14400)
        self.assertEqual(spec['max_kills'], 600)
        self.assertEqual(spec['consumables']['resupply']['food_target_count'], 160)
        self.assertEqual(spec['consumables']['resupply']['food_min_trigger_count'], 140)

    def test_validate_stages_checks_bag_full_policy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'data/stages').mkdir(parents=True)
            (root / 'data/leveling_stages.json').write_text(
                json.dumps({'stages': []}), encoding='utf-8',
            )
            anchor = [3598.0, -4395.0, 115.33]
            goal = [3848.0, -5145.0, 135.76]
            bad_stage = {
                'stage_id': 'bad_policy',
                'start_level': 48,
                'stop_level': 51,
                'bounds': [3800, 3900, -5200, -5000],
                'bag_full_policy': 'greedy_wrong',
                'base': {
                    'login_anchor': anchor,
                    'out': [anchor, goal],
                    'back': [goal, anchor],
                },
            }
            (root / 'data/stages/bad_policy.json').write_text(
                json.dumps(bad_stage), encoding='utf-8',
            )
            res = ops.validate_stages(root=root)
            self.assertFalse(res['ok'])
            self.assertIn('invalid bag_full_policy', '\n'.join(res['issues']))

    def test_chain_forwards_bag_full_policy_and_resumes_after_economy_return(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            plan_path = ROOT / 'data/stages/48_51_azshara_bearshead_ne.json'
            anchor = json.loads(plan_path.read_text(encoding='utf-8'))['base']['login_anchor']
            launches = []
            seg_idx = [0]

            def fake_launch(plan, run_id, **kw):
                launches.append((run_id, dict(kw)))
                seg_idx[0] += 1
                return {'pid': 9900 + seg_idx[0], 'run': run_id}

            def fake_db(_guid):
                if seg_idx[0] >= 2:
                    return {
                        'epoch': 2000.0, 'level': 51, 'xp': 120, 'health': 3100,
                        'online': 0, 'flags': 0, 'durability_ratio': 0.95, 'position': list(anchor),
                    }
                return {
                    'epoch': 1000.0 + seg_idx[0] * 100, 'level': 50, 'xp': 1000 + seg_idx[0] * 25000,
                    'health': 3000, 'online': 0, 'flags': 0, 'durability_ratio': 0.95, 'position': list(anchor),
                }

            def fake_read_report(path):
                # Segment 1 ends with bag_full_economy_return; segment 2 reaches level 51.
                if seg_idx[0] == 1:
                    return {
                        'run': path.stem.removeprefix('trial_'),
                        'started': 1000.0, 'field_start': 1020.0, 'field_end': 1080.0, 'finished': 1100.0,
                        'safe65': True, 'field_stop': 'bag_full_economy_return', 'kills': 20,
                        'session_ending': {'closed_after': 'logout', 'transport_closed': True},
                        'initial': {'level': 50, 'xp': 1000}, 'final': {'level': 50, 'xp': 26000},
                    }
                return {
                    'run': path.stem.removeprefix('trial_'),
                    'started': 1110.0, 'field_start': 1130.0, 'field_end': 1190.0, 'finished': 1200.0,
                    'safe65': True, 'field_stop': 'stop_level_reached', 'kills': 25,
                    'session_ending': {'closed_after': 'logout', 'transport_closed': True},
                    'initial': {'level': 50, 'xp': 26000}, 'final': {'level': 51, 'xp': 120},
                }

            def fake_postcheck(report_path, **kw):
                rep = fake_read_report(Path(report_path))
                db = fake_db('9')
                spec = json.loads(plan_path.read_text(encoding='utf-8'))
                verdict = pc.evaluate_postcheck(rep, spec=spec, db=db, active_processes=[])
                return {
                    'run_id': rep['run'],
                    'summary': {
                        'kills': rep['kills'],
                        'xp_net': 25000,
                        'level_start': rep['initial']['level'],
                        'level_end': rep['final']['level'],
                        'field_stop': rep['field_stop'],
                        'field_s': 60.0,
                        'wall_s': 100.0,
                        'wall_xph': 90000.0,
                        'field_xph': 150000.0,
                    },
                    'verdict': verdict,
                    'db': db,
                }

            sup = lc.ChainSupervisor(
                plan_path,
                char_guid='9',
                stop_level=51,
                run_prefix='test_bfp_eco',
                max_segments=3,
                bag_full_policy='economy',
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
                hash_fn=lambda _plan_path=None: {'scripts/agent_wow_rectangle_worker.py': 'abc'},
                read_report_fn=fake_read_report,
                sleep_fn=lambda _s: None,
                check_runtime_bins=False,
                check_locks=False,
            )
            state = sup.run()
            self.assertEqual(state['state'], 'done')
            self.assertEqual(state['reason'], 'stop_level_reached_and_verified')
            self.assertEqual(len(launches), 2)
            self.assertEqual(launches[0][1].get('bag_full_policy'), 'economy')
            self.assertEqual(launches[1][1].get('bag_full_policy'), 'economy')


if __name__ == '__main__':
    unittest.main()
