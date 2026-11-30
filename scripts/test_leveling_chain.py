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


if __name__ == '__main__':
    unittest.main()
