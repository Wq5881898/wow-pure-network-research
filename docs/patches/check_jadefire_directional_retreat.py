"""Exercise the staged retreat with fake movement and no game connection."""

import ast
import builtins
from pathlib import Path
import unittest

import agent_wow_rectangle_worker as worker
from build_jadefire_directional_retreat import WORKER, staged_source


def load_staged_functions():
    source = staged_source(Path(WORKER).read_text(encoding='utf-8'))
    compile(source, WORKER, 'exec')
    tree = ast.parse(source)
    names = {'reverse_ingress_heading', 'retreat_direction_allows', 'execute_field_leash_retreat_and_resume'}
    module = ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names], type_ignores=[])
    scope = {**vars(worker), '__builtins__': builtins}
    exec(compile(module, WORKER, 'exec'), scope)
    return scope


class DirectionalRetreatTests(unittest.TestCase):
    def setUp(self):
        self.code = load_staged_functions()

    def run_route(self, path, *, clears_at=None):
        pos = list(path[0]); anchor = list(path[-1]); clock = [0.0]
        escape = {'origin': list(pos), 'points': worker.points(path), 'safe_anchor': anchor}
        rpc_calls = []; sent = []; recovery_at = []

        def state():
            return {'self': {'health': 1200, 'in_combat': clears_at is None or pos[0] < clears_at}}

        self.code['is_field_leash_safe'] = lambda st, *a, **kw: (not st['self']['in_combat'], None)

        def rpc(method, params):
            rpc_calls.append(method)
            if method == 'bridge.follow_path':
                sent.extend(worker.xyz(p) for p in params['points'])
                return {'result': {'submittedPosition': sent[-1]}}
            self.assertEqual(method, 'bridge.stop_attack')
            return {}

        def recover(*a, **kw):
            self.assertFalse(state()['self']['in_combat'])
            self.assertEqual(kw['target_ratio'], .95)
            recovery_at.append(tuple(pos))
            return 'ready', {}

        def forbidden(*a, **kw):
            self.fail('directional retreat called a turn, counterattack, or fallback hook')

        def sleep(seconds):
            self.assertFalse(state()['self']['in_combat'], 'paused before combat cleared')
            clock[0] += seconds

        ok, report = self.code['execute_field_leash_retreat_and_resume'](
            reason='jadefire_peel_after_one', kills_so_far=1, anchor=anchor,
            self_guid='9', hostile=set(), deadline=1000, stop_requested={},
            get_pos=lambda: pos, set_pos=lambda p: pos.__setitem__(slice(None), p[:3]),
            get_escape=lambda: escape, set_escape=lambda p: escape.update(p), drain_fn=state,
            rpc_fn=rpc, stream_now_fn=lambda: 0.0, wait_recovery_fn=recover,
            inside_fn=lambda _: True, return_to_bounds_fn=forbidden,
            hamstring_before_fn=forbidden, hamstring_mid_fn=forbidden, needs_hamstring_chunk_fn=forbidden,
            incoming_handoff_fn=forbidden, fallback_anchor_resume_fn=forbidden,
            retreat_heading=(1., 0.), target_hp_ratio=.95,
            clock=lambda: clock[0], sleep=sleep)
        self.assertEqual(rpc_calls.count('bridge.stop_attack'), 1)
        self.assertTrue(sent)
        self.assertTrue(all(b[0] >= a[0]-.15 for a,b in zip(sent,sent[1:])))
        return ok, report, sent, recovery_at

    def test_runs_reviewed_bend_then_recovers_only_after_leash(self):
        ok, report, sent, recovered = self.run_route([(0,0,0),(10,0,0),(10,6,0),(25,6,0),(40,6,0)], clears_at=20)
        self.assertTrue(ok, report)
        self.assertIn([10,6,0], sent)
        self.assertEqual(len(recovered), 1)
        self.assertGreaterEqual(recovered[0][0], 20)

    def test_stops_sending_at_unreviewed_reverse_with_aggro_still_active(self):
        ok, report, sent, recovered = self.run_route([(0,0,0),(10,0,0),(18,0,0),(12,5,0),(25,5,0)])
        self.assertFalse(ok)
        self.assertEqual(report['status'], 'directional_route_blocked')
        self.assertEqual(sent[-1][:2], [18,0])
        self.assertFalse(recovered)

    def test_heading_uses_accepted_move_and_rejects_stale_origin(self):
        heading = self.code['reverse_ingress_heading']
        moves = [{'phase':'approach','origin':[7.,8.,0.],'actual':[10.,12.,0.]}]
        self.assertEqual(heading(moves,[10.,12.,0.]),(-.6,-.8))
        self.assertIsNone(heading(moves,[10.,13.,0.]))

    def test_exhausted_route_does_not_fall_back_or_heal_under_aggro(self):
        ok, report, sent, recovered = self.run_route([(0,0,0),(10,0,0),(20,0,0)])
        self.assertFalse(ok)
        self.assertEqual(report['status'], 'directional_route_exhausted')
        self.assertEqual(sent[-1], [20,0,0])
        self.assertFalse(recovered)


if __name__ == '__main__':
    unittest.main()
