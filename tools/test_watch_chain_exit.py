"""Offline unit tests for tools/watch_chain_exit.py."""
import io
import json
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'tools') not in sys.path:
    sys.path.insert(0, str(ROOT / 'tools'))

import watch_chain_exit as wce


def _sample_state(state, *, reason=None, sup_pid=1001, sup_tok='tokA', wrk_pid=1002, wrk_tok='tokB'):
    return {
        'chain_id': 'ora_ashenvale_r1',
        'stage_id': '27_30_ashenvale_splintertree_5yd',
        'char_guid': '14',
        'state': state,
        'reason': reason,
        'supervisor_pid': sup_pid,
        'supervisor_token': sup_tok,
        'worker_pid': wrk_pid,
        'worker_token': wrk_tok,
        'totals': {
            'segments_completed': 3,
            'total_kills': 142,
            'total_xp_net': 31200,
        },
    }


class WatchChainExitTests(unittest.TestCase):
    def test_silent_during_active_then_exits_0_on_done_and_stop_level(self):
        """Sleeps silently through running_segment -> cooldown, then exits 0 on done / stop_level_reached."""
        for terminal_state in ('done', 'stop_level_reached', 'stopped_after_segment'):
            with tempfile.TemporaryDirectory() as td:
                cache = Path(td)
                state_path = cache / 'leveling_chain_guid14_state.json'
                snapshots = [
                    _sample_state('running_segment'),
                    _sample_state('cooldown'),
                    _sample_state(terminal_state, reason='stop_level_reached_and_verified'),
                ]
                idx = {'i': 0}
                sleeps = []

                def fake_read(p):
                    state_path.write_text(json.dumps(snapshots[idx['i']]), encoding='utf-8')
                    return wce.read_json_safe(p)

                def fake_sleep(sec):
                    sleeps.append(sec)
                    idx['i'] += 1

                buf = io.StringIO()
                rc = wce.watch_chain(
                    '14',
                    interval=30,
                    cache_dir=cache,
                    read_fn=fake_read,
                    alive_fn=lambda pid, tok: pid in (1001, 1002),
                    sleep_fn=fake_sleep,
                    out_stream=buf,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(sleeps, [30.0, 30.0])
                lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
                self.assertEqual(len(lines), 1)
                self.assertIn(f'watch_exit rc=0 guid=14', lines[0])
                self.assertIn(f'state={terminal_state}', lines[0])
                self.assertIn('kills=142', lines[0])

    def test_exits_2_immediately_on_stopped_fault(self):
        """Returns 2 immediately with compact reason when chain enters stopped_fault."""
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            # Also exercises legacy naming leveling_chain_guid14.json fallback.
            legacy = cache / 'leveling_chain_guid14.json'
            legacy.write_text(
                json.dumps(_sample_state('stopped_fault', reason='worker_exited_nonzero')),
                encoding='utf-8',
            )
            sleeps = []
            buf = io.StringIO()
            rc = wce.watch_chain(
                '14',
                interval=30,
                cache_dir=cache,
                alive_fn=lambda pid, tok: False,
                sleep_fn=sleeps.append,
                out_stream=buf,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(sleeps, [])
            out = buf.getvalue().strip()
            self.assertIn('watch_exit rc=2 guid=14', out)
            self.assertIn('state=stopped_fault', out)
            self.assertIn('reason=worker_exited_nonzero', out)

    def test_exits_2_when_supervisor_dies_mid_segment(self):
        """Detects dead supervisor even if state file is still stuck in running_segment."""
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            state_path = cache / 'leveling_chain_guid14_state.json'
            state_path.write_text(json.dumps(_sample_state('running_segment')), encoding='utf-8')
            alive_checks = {'n': 0}
            sleeps = []

            def fake_alive(pid, tok):
                if pid == 1001:
                    alive_checks['n'] += 1
                    return alive_checks['n'] == 1  # alive on first poll, dead on second
                return False

            buf = io.StringIO()
            rc = wce.watch_chain(
                '14',
                interval=15,
                cache_dir=cache,
                alive_fn=fake_alive,
                sleep_fn=sleeps.append,
                out_stream=buf,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(sleeps, [15.0])
            out = buf.getvalue().strip()
            self.assertIn('watch_exit rc=2 guid=14', out)
            self.assertIn('state=running_segment', out)
            self.assertIn('reason=supervisor_dead', out)
            self.assertIn('sup_alive=False', out)


if __name__ == '__main__':
    unittest.main()
