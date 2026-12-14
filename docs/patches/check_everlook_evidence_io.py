"""Offline verification of the staged writer against a completed long-run report."""
import ast
import json
import math
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from agent_wow_evidence_writer import LatestEvidenceWriter, LiveTrialSnapshot, write_snapshot
from build_everlook_evidence_io import ROOT, sources


class EvidenceIOTests(unittest.TestCase):
    def test_stalled_disk_keeps_only_latest_pending_snapshot(self):
        entered = threading.Event()
        release = threading.Event()
        writes = []

        def slow_disk(path, payload):
            writes.append(payload)
            if len(writes) == 1:
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('test did not release writer')
            write_snapshot(path, payload)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'report.json'
            writer = LatestEvidenceWriter(path, slow_disk)
            try:
                writer.submit({'seq': 1})
                self.assertTrue(entered.wait(3))
                writer.submit({'seq': 2})
                writer.submit({'seq': 3})
                self.assertFalse(path.exists())
            finally:
                release.set()
                writer.close()
            self.assertEqual(writes, [{'seq': 1}, {'seq': 3}])
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'seq': 3})
            # Finalization may replace the compact report only after the writer joins.
            write_snapshot(path, {'finished': 4})
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'finished': 4})

    def test_publication_failure_surfaces_on_close(self):
        def failed_disk(*_):
            raise PermissionError('injected')

        writer = LatestEvidenceWriter('unused', failed_disk)
        writer.submit({'seq': 1})
        with self.assertRaisesRegex(RuntimeError, 'not written'):
            writer.close()

    def test_runtime_checkpoint_throttle_deferral_and_detached_prefix(self):
        source = next(after for path, _, after in sources() if path.endswith('/agent_wow_session.py'))
        tree = ast.parse(source)
        backend = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'PureNetworkBackend')
        method = next(node for node in backend.body if isinstance(node, ast.FunctionDef) and node.name == 'write_checkpoint')
        out = []
        namespace = {'time': time, 'json': json}
        exec(compile(ast.Module(body=[method], type_ignores=[]), 'session_checkpoint', 'exec'), namespace)
        save = namespace['write_checkpoint']
        packet = {'sequence': 1, 'monotonic_ms': 100, 'opcode': 9, 'payload_base64': ''}
        b = SimpleNamespace(packets=[packet], cursor=1, checkpoint_path=Path('unused'),
                            checkpoint_interval_seconds=60.0, _checkpoint_defer_depth=0,
                            live_checkpoint_writer=SimpleNamespace(submit=out.append))
        self.assertTrue(save(b, now=100))
        b.packets.append({**packet, 'sequence': 2})
        b.cursor = 2
        self.assertFalse(save(b, now=120))
        b._checkpoint_defer_depth = 1
        self.assertFalse(save(b, now=180))
        self.assertTrue(save(b, force=True, now=180))
        self.assertEqual([len(r['packets']) for r in out], [1, 2])
        self.assertTrue(all(not r['capture_complete'] for r in out))

    def test_drain_keeps_decoding_while_checkpoint_write_is_blocked(self):
        source = next(after for path, _, after in sources() if path.endswith('/agent_wow_session.py'))
        backend = next(node for node in ast.parse(source).body
                       if isinstance(node, ast.ClassDef) and node.name == 'PureNetworkBackend')
        methods = [node for node in backend.body if isinstance(node, ast.FunctionDef)
                   and node.name in ('drain', 'write_checkpoint')]
        for method in methods:
            method.decorator_list = []
        scope = {'time': time, 'session_process_evidence': lambda _: {}}
        exec(compile(ast.Module(body=methods, type_ignores=[]), 'session_drain', 'exec'), scope)

        class Backend(SimpleNamespace):
            drain = scope['drain']
            write_checkpoint = scope['write_checkpoint']

            def rpc(self, method, params):
                self.assert_poll(method)
                seq = int(params['after']) + 1
                return {'result': {'sessionId': 'offline', 'lastSequence': seq,
                                   'packets': [{'sequence': seq, 'opcode': 9, 'payload': ''}]}}

            @staticmethod
            def assert_poll(method):
                if method != 'bridge.poll':
                    raise AssertionError(method)

        entered, release = threading.Event(), threading.Event()
        seen = []

        def stalled_disk(_, snapshot):
            entered.set()
            if not release.wait(3):
                raise TimeoutError('drain waited for the checkpoint writer')
            seen.append([packet['sequence'] for packet in snapshot['packets']])

        writer = LatestEvidenceWriter('unused', stalled_disk)
        b = Backend(cursor=0, session=None, session_id=None, packets=[], incremental_cursor=0,
                    incremental=SimpleNamespace(apply=lambda packets: {'sequence': packets[-1]['sequence'], 'errors': []}),
                    self_guid='9', checkpoint_path=Path('unused'), checkpoint_interval_seconds=0.0,
                    connection_evidence=SimpleNamespace(update=lambda *_: None), live_checkpoint_writer=writer)
        try:
            self.assertEqual(b.drain()['sequence'], 1)
            self.assertTrue(entered.wait(3))
            self.assertEqual(b.drain()['sequence'], 2)
            self.assertTrue(b.state['transport_poll']['caught_up'])
            self.assertFalse(release.is_set())
        finally:
            release.set()
            writer.close()
        self.assertEqual(seen, [[1], [1, 2]])

    def test_long_run_live_summary_keeps_supervisor_progress(self):
        path = ROOT / 'results/pure_network/trial_everlook_55_58_r3_20261211_s2.json'
        if not path.is_file():
            self.skipTest('local long-run evidence is unavailable')
        report = json.loads(path.read_text(encoding='utf-8'))
        model = LiveTrialSnapshot()
        partial = dict(report, units=report['units'][:30], contact_attempts=report['contact_attempts'][:10])
        first = model.take(partial)
        result = model.take(report)
        count = lambda rows: sum(u.get('terminal') == 'dead' or u.get('result') == 'target_dead' for u in rows)
        self.assertEqual(count(result['units']), count(report['units']))
        self.assertEqual(len(first['units']), 30)
        self.assertEqual(result['units'][-1]['after']['level'], report['units'][-1]['after']['level'])
        self.assertEqual(result['units'][-1]['after']['xp'], report['units'][-1]['after']['xp'])
        self.assertEqual(result['live_stale_dispatches'], 557)
        self.assertNotIn('safe65', result)
        self.assertNotIn('finished', result)
        sys.path.insert(0, str(ROOT / 'scripts'))
        try:
            from leveling_postcheck import evaluate_postcheck
            verdict = evaluate_postcheck(result)
        finally:
            sys.path.remove(str(ROOT / 'scripts'))
        self.assertEqual(verdict['decision'], 'stop_fault')
        self.assertIn('safe65_not_confirmed', verdict['faults'])
        print(f'live report: {len(json.dumps(result).encode()):,} bytes; full report: {path.stat().st_size:,} bytes', flush=True)

    def test_full_long_run_checkpoint_round_trips(self):
        path = ROOT / 'results/pure_network/agent_wow_bridge_everlook_55_58_r3_20261211_s2.checkpoint.packets.json'
        if not path.is_file():
            self.skipTest('local long-run checkpoint is unavailable')
        checkpoint = json.loads(path.read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'checkpoint.json'
            writer = LatestEvidenceWriter(target)
            writer.submit(dict(checkpoint, packets=tuple(checkpoint['packets'])))
            writer.close()
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), checkpoint)

    def test_disk_blockage_does_not_relax_or_consume_dispatch_budget(self):
        source = next(after for path, _, after in sources() if path.endswith('/agent_wow_rectangle_worker.py'))
        guard = next(node for node in ast.parse(source).body
                     if isinstance(node, ast.FunctionDef) and node.name == 'evaluate_dispatch_guard')
        scope = dict(time=time, math=math, REFRESH_DEADLINE_GRACE_SECONDS=60,
                     current_char_guid=lambda: '9', jadefire_aggressive_pack=lambda: False,
                     directed_attacker_ids=lambda *_: set(), level_in_stage=lambda level: 58 <= level < 60,
                     combat_floor=lambda: 900, jadefire_committed_pack=lambda *_, **__: False,
                     estimated_position=lambda unit, now: (unit['position'], 'fixture'),
                     active_attackers=lambda *_: [], occupied=lambda *_: False,
                     allowed=lambda *_, **__: True, P={'continuous_grind': True})
        exec(compile(ast.Module(body=[guard], type_ignores=[]), 'dispatch_guard', 'exec'), scope)
        state = {'self': {'level': 59, 'health': 3600, 'in_combat': False},
                 'visible_objects': [{'guid': 'fixture', 'position': [4.9, 0, 0]}],
                 'transport_poll': {'caught_up': True}}
        origin = [0, 0, 0]
        contact = {'monotonic_ms': 0, 'distance': 4.9}

        def check(before_ms, after_ms):
            clock = iter([before_ms, after_ms])
            reason, _ = scope['evaluate_dispatch_guard'](
                state, 'fixture', 'fixture', origin, lambda: next(clock), 10, 1,
                contact, {'origin': origin, 'points': []}, origin, set(), False, None,
                lambda *_: True, lambda *_: True, lambda *_: [], 1)
            return reason[0] if reason else None

        entered, release = threading.Event(), threading.Event()

        def stalled_disk(*_):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('test did not release writer')

        writer = LatestEvidenceWriter('unused', stalled_disk)
        try:
            writer.submit({'sequence': 1})
            self.assertTrue(entered.wait(3))
            writer.submit({'sequence': 2})
            self.assertFalse(release.is_set())
            self.assertIsNone(check(440, 499))
            self.assertEqual(check(440, 501), 'dispatch_contact_stale_postcheck')
            self.assertEqual(check(501, 501), 'dispatch_contact_stale_precheck')
            state['visible_objects'][0]['position'] = [5.1, 0, 0]
            self.assertEqual(check(440, 499), 'dispatch_distance_exceeds_5')
        finally:
            release.set()
            writer.close()

    def test_staged_sources_compile(self):
        for path, _, after in sources():
            compile(after, path, 'exec')


if __name__ == '__main__':
    unittest.main(verbosity=2)
