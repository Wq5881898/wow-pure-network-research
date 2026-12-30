"""Unit tests for scripts/leveling_chain.py (zero live logins)."""
import json
import signal
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import leveling_chain as lc


def _make_stage(td, *, start_level=18, stop_level=19):
    anchor = [55.2058, -2695.69, 92.3308]
    goal = [700.0, -2581.0, 91.41]
    stage = {
        'stage_id': '18_19_test',
        'start_level': start_level,
        'stop_level': stop_level,
        'min_start_health': 350,
        'min_durability_ratio': 0.30,
        'bounds': [640, 800, -2705, -2490],
        'base': {'login_anchor': anchor, 'goal': goal, 'out': [anchor, goal], 'back': [goal, anchor]},
        'field_seconds': 1440,
        'max_kills': 50,
    }
    path = Path(td) / 'stage.json'
    path.write_text(json.dumps(stage), encoding='utf-8')
    return path


def _db(level=18, xp=10000, dur=0.95, epoch=2000.0, online=0, flags=0, health=408):
    return {
        'epoch': epoch,
        'char_guid': '9',
        'level': level,
        'xp': xp,
        'health': health,
        'online': online,
        'flags': flags,
        'position': [55.2058, -2695.69, 92.3308],
        'durability_ratio': dur,
    }


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = float(start)

    def now(self):
        return self.t

    def sleep(self, dt):
        self.t += float(dt)


class ChainSupervisorTests(unittest.TestCase):
    def test_preflight_blocks_stop_level_and_allows_eligible_band(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            ok = lc.preflight_stage(
                plan, char_guid='9', check_runtime_bins=False, check_locks=False,
                db_fn=lambda _: _db(level=18), ps_fn=lambda: [],
            )
            self.assertTrue(ok['ready'])
            self.assertEqual(ok['blockers'], [])

            done = lc.preflight_stage(
                plan, char_guid='9', check_runtime_bins=False, check_locks=False,
                db_fn=lambda _: _db(level=19), ps_fn=lambda: [],
            )
            self.assertFalse(done['ready'])
            self.assertTrue(any('already_at_or_above_stop_level' in b for b in done['blockers']))

    def test_multi_segment_chain_runs_ready_then_done(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            results_dir = Path(td) / 'results'
            results_dir.mkdir()
            clock = FakeClock(1000.0)
            launched = []
            db_state = [_db(level=18, xp=12000, epoch=1000.0)]

            def launch_fn(p, run_id, **kw):
                launched.append(run_id)
                rep = results_dir / f'trial_{run_id}.json'
                rep.write_text(json.dumps({'run': run_id, 'field_start': clock.now(), 'units': []}), encoding='utf-8')
                return {'run': run_id, 'pid': 4000 + len(launched)}

            poll_counts = {}

            def alive_fn(pid, tok=None):
                poll_counts[pid] = poll_counts.get(pid, 0) + 1
                return poll_counts[pid] <= 1

            def postcheck_fn(report_path, **kw):
                seg_n = len(launched)
                if seg_n == 1:
                    db_state[0] = _db(level=18, xp=15000, epoch=clock.now() + 1)
                    return {
                        'verdict': {'decision': 'ready', 'safe_offline': True, 'faults': [], 'warnings': []},
                        'summary': {'wall_s': 1800.0, 'field_s': 1440.0, 'kills': 30, 'gray_kills': 0, 'xp_net': 3000, 'wall_xph': 6000.0, 'field_xph': 7500.0, 'min_hp': 250, 'stop_reason': None},
                        'db': db_state[0],
                    }
                db_state[0] = _db(level=19, xp=50, epoch=clock.now() + 1)
                return {
                    'verdict': {'decision': 'done', 'safe_offline': True, 'faults': [], 'warnings': []},
                    'summary': {'wall_s': 1600.0, 'field_s': 1250.0, 'kills': 28, 'gray_kills': 0, 'xp_net': 2850, 'wall_xph': 6412.5, 'field_xph': 8208.0, 'min_hp': 240, 'stop_reason': 'stop_level_reached'},
                    'db': db_state[0],
                }

            sup = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='unit_chain', max_segments=5,
                poll_seconds=1.0, cooldown_seconds=2.0,
                state_file=Path(td) / 'state.json',
                results_dir=results_dir,
                launch_fn=launch_fn, postcheck_fn=postcheck_fn,
                db_fn=lambda _: db_state[0], ps_fn=lambda: [],
                pid_alive_fn=alive_fn, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None,
                hash_fn=lambda _: {'a': '1'},
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            res = sup.run()
            self.assertEqual(res['state'], 'done')
            self.assertEqual(len(launched), 2)
            self.assertEqual(res['totals']['total_kills'], 58)
            self.assertEqual(res['totals']['total_xp_net'], 5850)
            self.assertTrue(Path(res['summary_path']).is_file())

    def test_stall_watchdog_sends_single_graceful_sigint(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            results_dir = Path(td) / 'results'
            results_dir.mkdir()
            clock = FakeClock(1000.0)
            signals_sent = []

            def launch_fn(p, run_id, **kw):
                rep = results_dir / f'trial_{run_id}.json'
                rep.write_text(json.dumps({'run': run_id, 'field_start': 1000.0, 'units': []}), encoding='utf-8')
                return {'run': run_id, 'pid': 5555}

            def alive_fn(pid, tok=None):
                return len(signals_sent) == 0

            def signal_fn(pid, sig):
                signals_sent.append((pid, sig))

            def postcheck_fn(report_path, **kw):
                return {
                    'verdict': {'decision': 'stopped_by_signal', 'safe_offline': True, 'faults': [], 'warnings': ['stopped_cleanly_by:graceful_stop_signal:2']},
                    'summary': {'wall_s': 700.0, 'field_s': 600.0, 'kills': 0, 'gray_kills': 0, 'xp_net': 0, 'stop_reason': 'graceful_stop_signal:2'},
                    'db': _db(level=18, epoch=clock.now() + 1),
                }

            sup = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='stall_test', max_segments=3,
                stall_seconds=120.0, poll_seconds=60.0, cooldown_seconds=0.0,
                state_file=Path(td) / 'state.json', results_dir=results_dir,
                launch_fn=launch_fn, postcheck_fn=postcheck_fn,
                db_fn=lambda _: _db(level=18), ps_fn=lambda: [],
                pid_alive_fn=alive_fn, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=signal_fn, hash_fn=lambda _: {'a': '1'},
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            res = sup.run()
            self.assertEqual(signals_sent, [(5555, signal.SIGINT)])
            self.assertEqual(res['state'], 'stopped_by_signal')
            self.assertTrue(res['segments'][0]['stall_triggered'])

    def test_zero_progress_circuit_breaker_and_hash_drift_and_repair_halt(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            results_dir = Path(td) / 'results'
            results_dir.mkdir()
            clock = FakeClock(1000.0)
            launched = []

            def launch_fn(p, run_id, **kw):
                launched.append(run_id)
                rep = results_dir / f'trial_{run_id}.json'
                rep.write_text(json.dumps({'run': run_id}), encoding='utf-8')
                return {'run': run_id, 'pid': 6000 + len(launched)}

            # 1) Consecutive zero-progress circuit breaker stops at 2 segments.
            sup_zero = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='zero_test', max_segments=5,
                max_zero_progress=2, poll_seconds=1.0, cooldown_seconds=0.0,
                state_file=Path(td) / 'z_state.json', results_dir=results_dir,
                launch_fn=launch_fn,
                postcheck_fn=lambda rp, **kw: {
                    'verdict': {'decision': 'ready', 'safe_offline': True, 'faults': [], 'warnings': []},
                    'summary': {'wall_s': 400.0, 'field_s': 200.0, 'kills': 0, 'gray_kills': 0, 'xp_net': 0},
                    'db': _db(level=18),
                },
                db_fn=lambda _: _db(level=18), ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            r_zero = sup_zero.run()
            self.assertEqual(r_zero['state'], 'stopped_zero_progress_limit')
            self.assertEqual(len(launched), 2)

            # 2) Hash drift halts before launching second segment.
            hashes = [{'a': '1'}, {'a': '1'}, {'a': '2'}]
            idx = [0]

            def drift_hash(_):
                val = hashes[min(idx[0], len(hashes) - 1)]
                idx[0] += 1
                return val

            launched.clear()
            sup_hash = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='hash_test', max_segments=3,
                poll_seconds=1.0, cooldown_seconds=0.0,
                state_file=Path(td) / 'h_state.json', results_dir=results_dir,
                launch_fn=launch_fn,
                postcheck_fn=lambda rp, **kw: {
                    'verdict': {'decision': 'ready', 'safe_offline': True, 'faults': [], 'warnings': []},
                    'summary': {'wall_s': 500.0, 'field_s': 300.0, 'kills': 5, 'gray_kills': 0, 'xp_net': 500},
                    'db': _db(level=18),
                },
                db_fn=lambda _: _db(level=18), ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=drift_hash,
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            r_hash = sup_hash.run()
            self.assertEqual(r_hash['state'], 'stopped_hash_changed')
            self.assertEqual(len(launched), 1)

            # 3) Repair needed halts immediately after segment 1.
            launched.clear()
            sup_rep = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='repair_test', max_segments=3,
                poll_seconds=1.0, cooldown_seconds=0.0,
                state_file=Path(td) / 'r_state.json', results_dir=results_dir,
                launch_fn=launch_fn,
                postcheck_fn=lambda rp, **kw: {
                    'verdict': {'decision': 'repair_needed', 'safe_offline': True, 'faults': [], 'warnings': ['durability_below_gate:0.25<0.30']},
                    'summary': {'wall_s': 500.0, 'field_s': 300.0, 'kills': 5, 'gray_kills': 0, 'xp_net': 500},
                    'db': _db(level=18, dur=0.25),
                },
                db_fn=lambda _: _db(level=18), ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            r_rep = sup_rep.run()
            self.assertEqual(r_rep['state'], 'stopped_repair_needed')
            self.assertEqual(len(launched), 1)

    def test_dry_run_never_launches_worker(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            called = []
            sup = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='dry_test',
                results_dir=Path(td),
                launch_fn=lambda *a, **kw: called.append(a),
                db_fn=lambda _: _db(level=18), ps_fn=lambda: [],
                pid_token_fn=lambda pid: 'tok',
                hash_fn=lambda _: {'a': '1'},
                check_runtime_bins=False, check_locks=False,
            )
            res = sup.run(dry_run=True)
            self.assertEqual(res['state'], 'dry_run_ready')
            self.assertEqual(res['next_run_id'], 'dry_test_s1')
            self.assertEqual(called, [])

    def test_zone_reuse_level_override_and_compact_status(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)  # declared 18->19
            pre = lc.preflight_stage(
                plan, char_guid='9', stage_id='20_21_reuse', start_level=20, stop_level=21,
                db_fn=lambda _: _db(level=20), ps_fn=lambda: [],
                check_runtime_bins=False, check_locks=False,
            )
            self.assertTrue(pre['ready'])
            self.assertEqual(pre['stage_id'], '20_21_reuse')
            self.assertEqual(pre['level_band'], [20, 21])

            seen_launch = []
            seen_post = []
            def fake_launch(p, rid, **kw):
                seen_launch.append(kw)
                return {'pid': 555}
            def fake_post(rp, **kw):
                seen_post.append(kw)
                return {
                    'verdict': {'decision': 'done', 'safe_offline': True, 'faults': [], 'warnings': []},
                    'summary': {'wall_s': 400.0, 'field_s': 300.0, 'kills': 12, 'gray_kills': 0, 'xp_net': 1200, 'resume_count': 1, 'resume_s': 70.0},
                    'db': _db(level=21),
                }
            sup = lc.ChainSupervisor(
                plan, char_guid='9', stage_id='20_21_reuse', start_level=20, stop_level=21,
                run_prefix='reuse_test', max_segments=2, poll_seconds=0.05, cooldown_seconds=0.0,
                state_file=Path(td) / 'r_state.json', results_dir=Path(td),
                launch_fn=fake_launch, postcheck_fn=fake_post,
                db_fn=lambda _: _db(level=20), ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                check_runtime_bins=False, check_locks=False,
            )
            res = sup.run()
            self.assertEqual(res['state'], 'done')
            self.assertEqual(seen_launch[0]['start_level'], 20)
            self.assertEqual(seen_launch[0]['stop_level'], 21)
            self.assertEqual(seen_post[0]['stop_level'], 21)
            self.assertNotIn('no_bounds_expansion', seen_launch[0])

            seen_bexp = []
            sup2 = lc.ChainSupervisor(
                plan, char_guid='9', stage_id='20_21_reuse', start_level=20, stop_level=21,
                run_prefix='bexp_fwd_test', max_segments=1, poll_seconds=0.05, cooldown_seconds=0.0,
                no_bounds_expansion=True, bounds_expansion_dry_seconds=18.0,
                state_file=Path(td) / 'r_state2.json', results_dir=Path(td),
                launch_fn=lambda p, rid, **kw: (seen_bexp.append(kw), {'pid': 556})[1],
                postcheck_fn=fake_post,
                db_fn=lambda _: _db(level=20), ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                check_runtime_bins=False, check_locks=False,
            )
            sup2.run()
            self.assertTrue(seen_bexp[0]['no_bounds_expansion'])
            self.assertEqual(seen_bexp[0]['bounds_expansion_dry_seconds'], 18.0)
            self.assertEqual(res['totals']['total_resumes'], 1)
            compact = lc._format_status_compact(res)
            self.assertIn('chain=reuse_test', compact)
            self.assertIn('resumes=1', compact)
            self.assertLessEqual(len(compact.splitlines()), 3)

    def test_soft_stop_after_segment_marker_halts_cleanly_and_unlinks(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            results_dir = Path(td) / 'results'
            results_dir.mkdir()
            marker = Path(td) / 'stop_after_segment'
            clock = FakeClock(2000.0)
            launched = []

            def launch_fn(p, run_id, **kw):
                launched.append(run_id)
                rep = results_dir / f'trial_{run_id}.json'
                rep.write_text(json.dumps({'run': run_id, 'field_start': clock.now(), 'units': []}), encoding='utf-8')
                return {'run': run_id, 'pid': 6100 + len(launched)}

            def postcheck_fn(report_path, **kw):
                # Operator arms soft-stop marker while segment 1 is active
                lc.arm_stop_after_segment('9', reason='cutover_to_v4', marker_file=marker)
                self.assertTrue(marker.is_file())
                return {
                    'verdict': {'decision': 'ready', 'safe_offline': True, 'faults': [], 'warnings': []},
                    'summary': {'wall_s': 1800.0, 'field_s': 1500.0, 'kills': 35, 'gray_kills': 0, 'xp_net': 8000, 'wall_xph': 16000.0, 'field_xph': 19200.0, 'min_hp': 1200, 'stop_reason': None},
                    'db': _db(level=18, xp=18000, epoch=clock.now() + 1),
                }

            sup = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='soft_stop_unit', max_segments=5,
                poll_seconds=0.05, cooldown_seconds=0.0,
                state_file=Path(td) / 'state.json',
                stop_after_segment_file=marker,
                results_dir=results_dir,
                launch_fn=launch_fn, postcheck_fn=postcheck_fn,
                db_fn=lambda _: _db(level=18, xp=10000, epoch=clock.now()), ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            res = sup.run()
            self.assertEqual(res['state'], 'stopped_after_segment')
            self.assertEqual(res['reason'], 'cutover_to_v4')
            self.assertEqual(len(launched), 1)
            self.assertFalse(marker.exists())

    def test_first_death_auto_corpse_recovery_repairs_verifies_and_continues(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            results_dir = Path(td) / 'results'
            results_dir.mkdir()
            clock = FakeClock(3000.0)
            launched = []
            rec_calls = []
            town_calls = []
            anchor = [55.2058, -2695.69, 92.3308]
            db_state = [_db(level=18, xp=12000, dur=0.95, epoch=3000.0)]

            def launch_fn(p, run_id, **kw):
                launched.append(run_id)
                rep = results_dir / f'trial_{run_id}.json'
                rep.write_text(json.dumps({'run': run_id, 'field_start': clock.now(), 'units': []}), encoding='utf-8')
                return {'run': run_id, 'pid': 7100 + len(launched)}

            def postcheck_fn(report_path, **kw):
                if len(launched) == 1:
                    # Segment 1 dies in the field and logs out as a ghost at graveyard
                    db_state[0] = {
                        **_db(level=18, xp=14000, dur=0.80, epoch=clock.now() + 1, online=0, flags=16, health=1),
                        'position': [210.0, -2400.0, 95.0],
                    }
                    return {
                        'verdict': {
                            'decision': 'stop_fault',
                            'safe_offline': False,
                            'faults': [
                                'worker_error:RuntimeError: corpse recovery required',
                                'safe65_not_confirmed',
                                'death_reported',
                                'db_nonzero_flags:16',
                                'db_health_below_min:1<350',
                                'db_anchor_mismatch:334.0yd>0.5yd',
                            ],
                            'warnings': [],
                        },
                        'summary': {'wall_s': 600.0, 'field_s': 520.0, 'kills': 10, 'gray_kills': 0, 'xp_net': 2000, 'min_hp': 0, 'stop_reason': None},
                        'db': db_state[0],
                    }
                # Segment 2 succeeds and reaches stop_level
                db_state[0] = _db(level=19, xp=120, dur=0.96, epoch=clock.now() + 1, online=0, flags=32, health=420)
                return {
                    'verdict': {'decision': 'done', 'safe_offline': True, 'faults': [], 'warnings': []},
                    'summary': {'wall_s': 900.0, 'field_s': 800.0, 'kills': 20, 'gray_kills': 0, 'xp_net': 4000, 'min_hp': 300, 'stop_reason': 'stop_level_reached'},
                    'db': db_state[0],
                }

            def corpse_recover_fn(p, rid, **kw):
                rec_calls.append(rid)
                clock.sleep(15.0)
                db_state[0] = {
                    **_db(level=18, xp=14000, dur=0.70, epoch=clock.now(), online=0, flags=32, health=408),
                    'position': list(anchor),
                }
                return {
                    'ok': True,
                    'run_id': rid,
                    'report_path': str(results_dir / f'corpse_recovery_{rid}.json'),
                    'status': 'recovered_and_safe',
                    'revived': True,
                    'after': {'health': 408, 'max_health': 408, 'ghost': False, 'in_combat': False, 'anchor_dist': 0.0},
                }

            def town_service_fn(p, rid, **kw):
                town_calls.append(rid)
                clock.sleep(10.0)
                db_state[0] = {
                    **_db(level=18, xp=14000, dur=1.0, epoch=clock.now(), online=0, flags=32, health=408),
                    'position': [anchor[0] + 0.05, anchor[1], anchor[2]],
                }
                return {
                    'ok': True,
                    'run_id': rid,
                    'report_path': str(results_dir / f'town_service_{rid}.json'),
                    'status': 'completed',
                    'safe65': True,
                }

            sup = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='auto_rec_ok', max_segments=4,
                poll_seconds=0.05, cooldown_seconds=0.0,
                max_auto_corpse_recoveries=1,
                state_file=Path(td) / 'state.json',
                results_dir=results_dir,
                launch_fn=launch_fn, postcheck_fn=postcheck_fn,
                corpse_recover_fn=corpse_recover_fn, town_service_fn=town_service_fn,
                db_fn=lambda _: db_state[0], ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            res = sup.run()
            self.assertEqual(res['state'], 'done')
            self.assertEqual(len(launched), 2)
            self.assertEqual(len(rec_calls), 1)
            self.assertEqual(len(town_calls), 1)
            self.assertEqual(res['auto_corpse_recoveries'], 1)
            self.assertEqual(len(res['corpse_recoveries']), 1)
            self.assertEqual(res['corpse_recoveries'][0]['status'], 'recovered')
            self.assertIn('report_path', res['corpse_recoveries'][0]['corpse_recovery'])
            self.assertIn('report_path', res['corpse_recoveries'][0]['town_service'])
            self.assertLess(res['corpse_recoveries'][0]['anchor_distance'], 0.5)

    def test_death_close_requires_ghost_packet_and_no_session_owner(self):
        close = 'logout_unconfirmed:closed_after=death_or_ghost,transport_closed=True'
        post = {
            'verdict': {'decision': 'stop_fault', 'faults': [close, 'packet_player_zero_hp:[1786]']},
            'db': _db(flags=48, online=0, health=1),
            'active_processes': [],
        }
        self.assertTrue(lc.is_recoverable_death_fault(post))
        self.assertFalse(lc.is_recoverable_death_fault({**post, 'active_processes': [{'pid': 1}]}))
        self.assertFalse(lc.is_recoverable_death_fault({**post, 'db': _db(flags=32, online=0, health=1)}))
        self.assertFalse(lc.is_recoverable_death_fault({**post, 'verdict': {
            'decision': 'stop_fault', 'faults': [close, 'death_reported'],
        }}))

    def test_second_death_in_same_chain_halts_with_stopped_fault(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            results_dir = Path(td) / 'results'
            results_dir.mkdir()
            clock = FakeClock(4000.0)
            launched = []
            rec_calls = []
            town_calls = []
            db_state = [_db(level=18, xp=12000, dur=1.0, epoch=4000.0)]

            def launch_fn(p, run_id, **kw):
                launched.append(run_id)
                rep = results_dir / f'trial_{run_id}.json'
                rep.write_text(json.dumps({'run': run_id, 'field_start': clock.now(), 'units': []}), encoding='utf-8')
                return {'run': run_id, 'pid': 7200 + len(launched)}

            def postcheck_fn(report_path, **kw):
                db_state[0] = {
                    **_db(level=18, xp=13000 + len(launched) * 500, dur=0.80, epoch=clock.now() + 1, online=0, flags=16, health=1),
                    'position': [180.0, -2500.0, 92.0],
                }
                return {
                    'verdict': {
                        'decision': 'stop_fault',
                        'safe_offline': False,
                        'faults': ['worker_error:RuntimeError: corpse recovery required', 'death_reported', 'db_nonzero_flags:16'],
                        'warnings': [],
                    },
                    'summary': {'wall_s': 400.0, 'field_s': 350.0, 'kills': 5, 'gray_kills': 0, 'xp_net': 500, 'min_hp': 0, 'stop_reason': None},
                    'db': db_state[0],
                }

            def corpse_recover_fn(p, rid, **kw):
                rec_calls.append(rid)
                db_state[0] = _db(level=18, xp=13500, dur=0.70, epoch=clock.now(), online=0, flags=0, health=408)
                return {'ok': True, 'run_id': rid, 'status': 'recovered_and_safe', 'revived': True, 'after': {'health': 408, 'max_health': 408}}

            def town_service_fn(p, rid, **kw):
                town_calls.append(rid)
                db_state[0] = _db(level=18, xp=13500, dur=1.0, epoch=clock.now(), online=0, flags=0, health=408)
                return {'ok': True, 'run_id': rid, 'status': 'completed', 'safe65': True}

            sup = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='auto_rec_second_death', max_segments=4,
                poll_seconds=0.05, cooldown_seconds=0.0,
                max_auto_corpse_recoveries=1,
                state_file=Path(td) / 'state.json',
                results_dir=results_dir,
                launch_fn=launch_fn, postcheck_fn=postcheck_fn,
                corpse_recover_fn=corpse_recover_fn, town_service_fn=town_service_fn,
                db_fn=lambda _: db_state[0], ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            res = sup.run()
            self.assertEqual(res['state'], 'stopped_fault')
            self.assertIn('auto_corpse_recovery_limit_reached(1/1)', res['reason'])
            self.assertEqual(len(launched), 2)
            self.assertEqual(len(rec_calls), 1)
            self.assertEqual(len(town_calls), 1)
            self.assertEqual(res['auto_corpse_recoveries'], 1)

    def test_corpse_recovery_failure_or_verify_failure_halts_with_stopped_fault(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            results_dir = Path(td) / 'results'
            results_dir.mkdir()
            clock = FakeClock(5000.0)
            town_calls = []

            def launch_fn(p, run_id, **kw):
                rep = results_dir / f'trial_{run_id}.json'
                rep.write_text(json.dumps({'run': run_id, 'field_start': clock.now(), 'units': []}), encoding='utf-8')
                return {'run': run_id, 'pid': 7301}

            def death_post(report_path, **kw):
                return {
                    'verdict': {
                        'decision': 'stop_fault',
                        'safe_offline': False,
                        'faults': ['death_reported', 'db_nonzero_flags:16'],
                        'warnings': [],
                    },
                    'summary': {'wall_s': 200.0, 'field_s': 150.0, 'kills': 2, 'gray_kills': 0, 'xp_net': 200, 'min_hp': 0, 'stop_reason': None},
                    'db': _db(level=18, xp=12200, dur=0.80, epoch=clock.now() + 1, online=0, flags=16, health=1),
                }

            # Case A: corpse_recovery_run fails (hostiles converged) -> halts immediately without town service
            sup_fail = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='auto_rec_fail_a', max_segments=3,
                poll_seconds=0.05, cooldown_seconds=0.0,
                max_auto_corpse_recoveries=1,
                state_file=Path(td) / 'state_a.json',
                results_dir=results_dir,
                launch_fn=launch_fn, postcheck_fn=death_post,
                corpse_recover_fn=lambda p, rid, **kw: {'ok': False, 'run_id': rid, 'error': 'hostiles converged on the corpse'},
                town_service_fn=lambda p, rid, **kw: (town_calls.append(rid), {'ok': True})[1],
                db_fn=lambda _: _db(level=18, xp=12000, dur=1.0), ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            res_a = sup_fail.run()
            self.assertEqual(res_a['state'], 'stopped_fault')
            self.assertIn('auto_corpse_recovery_failed', res_a['reason'])
            self.assertEqual(res_a['auto_corpse_recoveries'], 0)
            self.assertEqual(town_calls, [])

            # Case B: corpse recovery & town service report ok, but DB durability is still 0.85 (< 1.0) -> verify fails and halts
            db_b = [_db(level=18, xp=12000, dur=1.0)]

            def ok_rec_b(p, rid, **kw):
                db_b[0] = _db(level=18, xp=12200, dur=0.85, online=0, flags=0, health=408)
                return {'ok': True, 'run_id': rid, 'status': 'recovered_and_safe', 'revived': True, 'after': {'health': 408, 'max_health': 408}}

            def ok_town_b(p, rid, **kw):
                # Simulates repair missed: durability stays 0.85
                return {'ok': True, 'run_id': rid, 'status': 'completed', 'safe65': True}

            sup_verify_fail = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='auto_rec_fail_b', max_segments=3,
                poll_seconds=0.05, cooldown_seconds=0.0,
                max_auto_corpse_recoveries=1,
                state_file=Path(td) / 'state_b.json',
                results_dir=results_dir,
                launch_fn=launch_fn, postcheck_fn=death_post,
                corpse_recover_fn=ok_rec_b, town_service_fn=ok_town_b,
                db_fn=lambda _: db_b[0], ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                clock_fn=clock.now, sleep_fn=clock.sleep,
                check_runtime_bins=False, check_locks=False,
            )
            res_b = sup_verify_fail.run()
            self.assertEqual(res_b['state'], 'stopped_fault')
            self.assertIn('auto_corpse_recovery_verify_failed', res_b['reason'])
            self.assertIn('durability_not_full', res_b['reason'])
            self.assertEqual(res_b['auto_corpse_recoveries'], 0)

    def test_max_auto_corpse_recoveries_zero_disables_recovery_immediately(self):
        with tempfile.TemporaryDirectory() as td:
            plan = _make_stage(td)
            results_dir = Path(td) / 'results'
            results_dir.mkdir()
            rec_calls = []

            def launch_fn(p, run_id, **kw):
                rep = results_dir / f'trial_{run_id}.json'
                rep.write_text(json.dumps({'run': run_id, 'field_start': 6000.0, 'units': []}), encoding='utf-8')
                return {'run': run_id, 'pid': 7401}

            def death_post(report_path, **kw):
                return {
                    'verdict': {
                        'decision': 'stop_fault',
                        'safe_offline': False,
                        'faults': ['worker_error:RuntimeError: corpse recovery required', 'death_reported', 'db_nonzero_flags:16'],
                        'warnings': [],
                    },
                    'summary': {'wall_s': 200.0, 'field_s': 150.0, 'kills': 2, 'gray_kills': 0, 'xp_net': 200, 'min_hp': 0, 'stop_reason': None},
                    'db': _db(level=18, xp=12200, dur=0.80, online=0, flags=16, health=1),
                }

            sup = lc.ChainSupervisor(
                plan, char_guid='9', run_prefix='auto_rec_zero', max_segments=3,
                poll_seconds=0.05, cooldown_seconds=0.0,
                max_auto_corpse_recoveries=0,
                state_file=Path(td) / 'state.json',
                results_dir=results_dir,
                launch_fn=launch_fn, postcheck_fn=death_post,
                corpse_recover_fn=lambda p, rid, **kw: (rec_calls.append(rid), {'ok': True})[1],
                town_service_fn=lambda p, rid, **kw: {'ok': True},
                db_fn=lambda _: _db(level=18, xp=12000, dur=1.0), ps_fn=lambda: [],
                pid_alive_fn=lambda pid, tok=None: False, pid_token_fn=lambda pid: f'tok_{pid}',
                signal_fn=lambda pid, sig: None, hash_fn=lambda _: {'a': '1'},
                check_runtime_bins=False, check_locks=False,
            )
            res = sup.run()
            self.assertEqual(res['state'], 'stopped_fault')
            self.assertIn('auto_corpse_recovery_limit_reached(0/0)', res['reason'])
            self.assertEqual(rec_calls, [])
            self.assertEqual(res['auto_corpse_recoveries'], 0)

            # Also verify non-death crashes / online faults are never classified as recoverable death faults
            self.assertFalse(lc.is_recoverable_death_fault({
                'verdict': {'decision': 'stop_fault', 'faults': ['worker_error:ValueError: unexpected bug']},
                'db': _db(flags=0, health=408),
            }))
            self.assertFalse(lc.is_recoverable_death_fault({
                'verdict': {'decision': 'stop_fault', 'faults': ['death_reported', 'db_still_online']},
                'db': _db(flags=16, online=1, health=1),
            }))

    def test_default_corpse_recover_reuses_stage_base_back_corridor_for_gadgetzan(self):
        import math
        import types
        from unittest import mock

        stage_path = Path(__file__).resolve().parents[1] / 'data/stages/43_46_tanaris_manual.json'
        spec = json.loads(stage_path.read_text(encoding='utf-8'))
        anchor = spec['base']['login_anchor']
        base_back = spec['base']['back']

        def fake_query(start, end, map_id=1):
            mid = [(start[i] + end[i]) / 2.0 for i in range(3)]
            return [list(map(float, start[:3])), mid, list(map(float, end[:3]))]

        # 1) Corpse in SE Tanaris loop joins base.back near goal and reuses east-gate corridor to anchor
        corpse_se = [-8300.0, -4100.0, 10.5]
        built = lc._build_corpse_retreat_via_base_back(corpse_se, anchor, base_back, map_id=1, query_fn=fake_query)
        self.assertIsNotNone(built)
        path_se, info_se = built
        self.assertLessEqual(math.dist(path_se[0], corpse_se), 0.1)
        self.assertLessEqual(math.dist(path_se[-1], anchor), 0.1)
        self.assertGreaterEqual(math.dist(info_se['join_point'], anchor), 65.0)
        # Verify east-gate waypoint [-7080, -3755] is traversed in the stitched corridor
        self.assertTrue(any(math.hypot(p[0] - (-7080.0), p[1] - (-3755.0)) < 1.0 for p in path_se))

        # 2) Corpse directly north of Gadgetzan north wall MUST NOT join inside town (<65yd of anchor);
        #    must route around to an outside-town base.back point (>=65yd from anchor, east gate)
        corpse_north = [-7150.0, -3600.0, 9.5]
        built_n = lc._build_corpse_retreat_via_base_back(corpse_north, anchor, base_back, map_id=1, query_fn=fake_query)
        self.assertIsNotNone(built_n)
        path_n, info_n = built_n
        self.assertGreaterEqual(math.dist(info_n['join_point'], anchor), 65.0)
        self.assertLessEqual(math.dist(path_n[-1], anchor), 0.1)

        # 3) Corpse already inside town (<=55yd of anchor) returns None so direct Detour is used
        self.assertIsNone(lc._build_corpse_retreat_via_base_back([-7160.0, -3770.0, 8.5], anchor, base_back, map_id=1, query_fn=fake_query))

        # 4) End-to-end default_corpse_recover prefers stage_base_back and passes Detour-only corridors to corpse_recovery_run.py
        with tempfile.TemporaryDirectory() as td:
            fake_cache = Path(td) / '.cache'
            fake_results = Path(td) / 'results'
            fake_results.mkdir(parents=True, exist_ok=True)
            rid = 'unit_gadgetzan_back_corridor'
            report_file = fake_results / f'corpse_recovery_{rid}.json'
            report_file.write_text(json.dumps({
                'status': 'recovered_and_safe',
                'revived': True,
                'corpse': {'position': corpse_se, 'map': 1},
                'after': {'health': 2131, 'ghost': False},
            }), encoding='utf-8')

            captured_cmd = []
            def fake_run(cmd, **kw):
                captured_cmd.extend(cmd)
                return types.SimpleNamespace(returncode=0, stdout='', stderr='')

            with mock.patch.object(lc, 'ROOT', Path(td)), \
                 mock.patch.object(lc, 'CACHE', fake_cache), \
                 mock.patch.object(lc, 'RESULTS', fake_results), \
                 mock.patch.object(lc, 'query_live_corpse', return_value={'position': corpse_se, 'map': 1}), \
                 mock.patch.object(lc, '_query_detour_surface_path', side_effect=fake_query), \
                 mock.patch.object(lc.subprocess, 'run', side_effect=fake_run):
                res = lc.default_corpse_recover(
                    stage_path, rid, char_guid='14',
                    db_state={'position': [-7100.0, -3850.0, 9.0], 'map': 1},
                    spec=spec,
                )
            self.assertTrue(res['ok'])
            self.assertEqual(res['retreat_corridor_source'], 'stage_base_back')
            self.assertIsNotNone(res['corridor_join'])
            tail_pts = json.loads((Path(td) / res['corridors']['tail']).read_text(encoding='utf-8'))['path']
            # tail_path is reversed(retreat_path), so tail_pts[0] is anchor and east-gate is included
            self.assertLessEqual(math.dist(tail_pts[0], anchor), 0.1)
            self.assertTrue(any(math.hypot(p[0] - (-7080.0), p[1] - (-3755.0)) < 1.0 for p in tail_pts))
            self.assertIn('--follow-corridor', captured_cmd)

    def test_default_corpse_recover_falls_back_to_2hop_ghost_relay_on_corridor_reject(self):
        import math
        import types
        from unittest import mock

        stage_path = Path(__file__).resolve().parents[1] / 'data/stages/43_46_tanaris_manual.json'
        spec = json.loads(stage_path.read_text(encoding='utf-8'))
        ghost_gy = [-8591.8, -3629.76, 13.5564]
        corpse_pos = [-8356.3, -3806.44, 9.94665]
        # Reject single-hop ghost->reclaim and the first 2 closest patrol relays, accept the 3rd relay
        accepted_relay = [-8447.73, -3809.43, 11.22423]
        queried_pairs = []

        def fake_query(start, end, map_id=1):
            s = list(map(float, start[:3]))
            e = list(map(float, end[:3]))
            queried_pairs.append((s, e))
            if math.dist(s, ghost_gy) < 1.0:
                if math.dist(e, accepted_relay) > 1.0:
                    raise RuntimeError('detour nav path rejected: surface walk left planned corridor')
            mid = [(s[i] + e[i]) / 2.0 for i in range(3)]
            return [s, mid, e]

        with tempfile.TemporaryDirectory() as td:
            fake_cache = Path(td) / '.cache'
            fake_results = Path(td) / 'results'
            fake_results.mkdir(parents=True, exist_ok=True)
            rid = 'unit_tanaris_ghost_2hop_relay'
            report_file = fake_results / f'corpse_recovery_{rid}.json'
            report_file.write_text(json.dumps({
                'status': 'recovered_and_safe',
                'revived': True,
                'corpse': {'position': corpse_pos, 'map': 1},
                'after': {'health': 2131, 'ghost': False},
            }), encoding='utf-8')

            captured_cmd = []
            def fake_run(cmd, **kw):
                captured_cmd.extend(cmd)
                return types.SimpleNamespace(returncode=0, stdout='', stderr='')

            with mock.patch.object(lc, 'ROOT', Path(td)), \
                 mock.patch.object(lc, 'CACHE', fake_cache), \
                 mock.patch.object(lc, 'RESULTS', fake_results), \
                 mock.patch.object(lc, 'query_live_corpse', return_value={'position': corpse_pos, 'map': 1}), \
                 mock.patch.object(lc, '_query_detour_surface_path', side_effect=fake_query), \
                 mock.patch.object(lc.subprocess, 'run', side_effect=fake_run):
                res = lc.default_corpse_recover(
                    stage_path, rid, char_guid='14',
                    db_state={'position': ghost_gy, 'map': 1},
                    spec=spec,
                )

            self.assertTrue(res['ok'])
            self.assertEqual(res['ghost_corridor_source'], 'stage_waypoint_2hop')
            self.assertIsNotNone(res['ghost_relay'])
            self.assertLessEqual(math.dist(res['ghost_relay']['relay_point'], accepted_relay), 0.1)
            self.assertGreaterEqual(res['ghost_relay']['candidates_tried'], 2)
            prefix_pts = json.loads((Path(td) / res['corridors']['prefix']).read_text(encoding='utf-8'))['path']
            self.assertLessEqual(math.dist(prefix_pts[0], ghost_gy), 0.1)
            self.assertTrue(any(math.dist(p, accepted_relay) < 0.1 for p in prefix_pts))
            self.assertLessEqual(math.dist(prefix_pts[-1], res['reclaim_point']), 0.1)
            self.assertIn('--follow-corridor', captured_cmd)

            # When all relays also fail, original single-hop error is re-raised
            def always_fail_ghost(start, end, map_id=1):
                if math.dist(start[:3], ghost_gy) < 1.0:
                    raise RuntimeError('detour nav path rejected: surface walk left planned corridor')
                s = list(map(float, start[:3]))
                e = list(map(float, end[:3]))
                return [s, [(s[i] + e[i]) / 2.0 for i in range(3)], e]

            with mock.patch.object(lc, 'ROOT', Path(td)), \
                 mock.patch.object(lc, 'CACHE', fake_cache), \
                 mock.patch.object(lc, 'RESULTS', fake_results), \
                 mock.patch.object(lc, 'query_live_corpse', return_value={'position': corpse_pos, 'map': 1}), \
                 mock.patch.object(lc, '_query_detour_surface_path', side_effect=always_fail_ghost):
                with self.assertRaisesRegex(RuntimeError, 'surface walk left planned corridor'):
                    lc.default_corpse_recover(
                        stage_path, rid + '_fail', char_guid='14',
                        db_state={'position': ghost_gy, 'map': 1},
                        spec=spec,
                    )


if __name__ == '__main__':
    unittest.main()
