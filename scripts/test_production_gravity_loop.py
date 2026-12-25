"""End-to-end tests for production gravity/falling loop:

- session._send_path chunking across cliff/terrace/multi-drop routes (mock rpc)
- live run_speed resolution from worldstate 0x0E2 into solve_path
- travel.py single solve_path, mode forwarding, and projectile landing gate
- rectangle_worker landing gates (0.15yd / 0.1yd) and safe long-fall re-chunking
- direct bridge.follow_path callers routed through surface_solver
"""
from __future__ import annotations

import base64
import math
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agent_wow_surface import (
    FallState,
    MotionSolver,
    SolvedTrajectory,
    SurfaceSample,
    chunk_solved_path,
    resolve_run_speed,
    send_solved_follow_path,
)
from agent_wow_worldstate import replay


class _CliffSurfaceProvider:
    """Synthetic deterministic cliff / multi-terrace height provider."""

    def __init__(self, height_fn, *, slope_fn=None, liquid_fn=None):
        self._height_fn = height_fn
        self._slope_fn = slope_fn or (lambda _x, _y: 0.0)
        self._liquid_fn = liquid_fn
        self.terrain = None
        self.vmap = None

    def sample_batch(self, points):
        out = []
        for x, y, ref_z in points:
            gz = float(self._height_fn(x, y))
            slope = float(self._slope_fn(x, y))
            liq = self._liquid_fn(x, y) if self._liquid_fn is not None else None
            depth = (liq - gz) if (liq is not None and liq > gz) else 0.0
            out.append(SurfaceSample(
                x=float(x), y=float(y), ref_z=float(ref_z), z=gz, source='map',
                normal_z=math.cos(math.radians(slope)), slope_deg=slope,
                ground_z=gz, liquid_z=liq, liquid_kind=(1 if liq is not None else None),
                water_depth=depth,
            ))
        return out


def _make_stub_session(solver, start_xyz, *, run_speed=None, state=None):
    from agent_wow_session import PureNetworkBackend

    backend = object.__new__(PureNetworkBackend)
    backend.run_id = 'test_gravity_e2e'
    backend.self_guid = '9'
    backend.cursor = 1
    backend.submitted_position = list(start_xyz)
    backend.current_position = list(start_xyz)
    backend.observed_position = list(start_xyz)
    backend.surface_solver = solver
    backend.allow_swim = True
    backend.fall_state = None
    backend.on_transport = False
    backend.run_speed = run_speed
    backend.walk_speed = None
    backend._last_speed_event_seq = 0
    backend.state = state or {'self': {'health': 1000, 'max_health': 1000, 'in_combat': False, 'ghost': False}}
    backend.position_context = SimpleNamespace(submitted=Mock())
    backend.last_solved_endpoint = None
    backend.last_solved_had_fall = False
    backend.last_solved_points = []
    sent_rpcs = []

    def fake_rpc(method, params):
        sent_rpcs.append((method, dict(params)))
        last = params['points'][-1]
        return {'result': {'submittedPosition': [last['x'], last['y'], last['z'], 0.0]}}

    backend.rpc = fake_rpc
    backend.drain = lambda: backend.state
    return backend, sent_rpcs


class ProductionGravityLoopTests(unittest.TestCase):
    def test_short_vertical_drop_reaches_bridge_at_contact_not_next_tick(self):
        solver = MotionSolver(_CliffSurfaceProvider(lambda x, y: 0.0))
        start = [0., 0., .3913307189941406]
        steps, _, event = solver.solve_fall_segment(start, [0., 0., 0.], xy_speed=0)
        self.assertEqual(event['fall_time_ms'], 201)
        backend, sent = _make_stub_session(solver, start)
        _, failure = backend._send_path([{k:s[k] for k in 'xyz'} for s in steps], run=True,
            pre_solved=True, fall_segments=[s['falling'] for s in steps],
            fall_step_ms=[s['step_ms'] for s in steps], fall_zspeeds=[-s['vz'] for s in steps])
        self.assertIsNone(failure)
        self.assertEqual(sent[0][1]['fallStepMs'], [50,50,50,50,1])

    def test_send_path_cliff_drop_never_cuts_mid_fall_normal_and_contact_stop(self):
        # Plateau z=20 for x <= 30, cliff drop to z=4 for x > 30, flat ground to x=70.
        provider = _CliffSurfaceProvider(lambda x, _y: 20.0 if x <= 30.0 else 4.0)
        solver = MotionSolver(provider)
        raw_points = (
            [{'x': float(x), 'y': 0.0, 'z': 20.0} for x in range(3, 31, 3)]
            + [{'x': 31.0, 'y': 0.0, 'z': 4.0}]
            + [{'x': float(x), 'y': 0.0, 'z': 4.0} for x in range(34, 71, 3)]
        )
        expected = solver.solve_path([0.0, 0.0, 20.0], raw_points, enable_gravity=True, run_speed=7.0)
        self.assertTrue(any(expected.fall_segments), 'route must trigger a real cliff fall')

        for contact_stop in (False, True):
            with self.subTest(contact_stop=contact_stop):
                backend, sent = _make_stub_session(solver, [0.0, 0.0, 20.0])
                replies, failure = backend._send_path(raw_points, run=True, contact_stop=contact_stop)
                self.assertIsNone(failure)
                self.assertGreater(len(sent), 1, 'long route must split into multiple RPC chunks')
                fall_chunks = 0
                for method, params in sent:
                    self.assertEqual(method, 'bridge.follow_path')
                    fs = params.get('fallSegments')
                    if fs:
                        fall_chunks += 1
                        self.assertEqual(len(fs), len(params['points']))
                        self.assertFalse(
                            fs[-1],
                            f'chunk must never cut at airborne fall=True point (contact_stop={contact_stop})',
                        )
                self.assertEqual(fall_chunks, 1, 'entire single cliff fall + landing must stay in one chunk')
                self.assertAlmostEqual(backend.submitted_position[0], expected.points[-1]['x'], places=3)
                self.assertAlmostEqual(backend.submitted_position[2], expected.points[-1]['z'], places=3)
                self.assertIsNotNone(backend.fall_state)
                self.assertFalse(backend.fall_state.active)

    def test_send_path_multi_terrace_drops_and_cross_call_fall_state_consistency(self):
        # Two separate drops: z=30 (x<=12) -> z=18 (12<x<=36) -> z=4 (x>36)
        def terrace_z(x, _y):
            if x <= 12.0:
                return 30.0
            if x <= 36.0:
                return 18.0
            return 4.0

        solver = MotionSolver(_CliffSurfaceProvider(terrace_z))
        raw_points = (
            [{'x': float(x), 'y': 0.0, 'z': 30.0} for x in range(3, 13, 3)]
            + [{'x': 13.0, 'y': 0.0, 'z': 18.0}]
            + [{'x': float(x), 'y': 0.0, 'z': 18.0} for x in range(16, 37, 3)]
            + [{'x': 37.0, 'y': 0.0, 'z': 4.0}]
            + [{'x': float(x), 'y': 0.0, 'z': 4.0} for x in range(40, 56, 3)]
        )
        backend, sent = _make_stub_session(solver, [0.0, 0.0, 30.0])
        replies, failure = backend._send_path(raw_points, run=True, contact_stop=True)
        self.assertIsNone(failure)
        self.assertGreaterEqual(len(replies), 2)
        for _method, params in sent:
            fs = params.get('fallSegments')
            if fs:
                self.assertFalse(fs[-1], 'no terrace drop chunk may cut while fall=True')
        self.assertFalse(backend.fall_state.active)

        # Cross-call fall_state continuity: call 1 ends mid-air, call 2 must receive that exact fall_state.
        seen_states = []

        class _SplitFallSolver:
            def solve_path(self, origin, points, **kwargs):
                seen_states.append(kwargs.get('fall_state'))
                if len(seen_states) == 1:
                    return SolvedTrajectory(
                        points=[{'x': 1.0, 'y': 0.0, 'z': 19.0}, {'x': 2.0, 'y': 0.0, 'z': 17.5}],
                        swim_segments=[False, False],
                        states=['falling', 'falling'],
                        sources=['gravity', 'gravity'],
                        fall_segments=[True, True],
                        end_fall_state=FallState(active=True, vz=-9.65, fall_time_ms=500, start_z=20.0),
                        summary={'fall_events': 1, 'fall_points': 2},
                    )
                return SolvedTrajectory(
                    points=[{'x': 3.0, 'y': 0.0, 'z': 15.5}, {'x': 4.0, 'y': 0.0, 'z': 14.0}],
                    swim_segments=[False, False],
                    states=['falling', 'ground'],
                    sources=['gravity', 'map'],
                    fall_segments=[True, False],
                    end_fall_state=FallState(active=False),
                    summary={'fall_events': 1, 'fall_points': 1},
                )

        b2, sent2 = _make_stub_session(_SplitFallSolver(), [0.0, 0.0, 20.0])
        _, err1 = b2._send_path([{'x': 2.0, 'y': 0.0, 'z': 17.5}], run=True)
        self.assertIsNone(err1)
        self.assertTrue(b2.fall_state.active)
        self.assertEqual(b2.fall_state.fall_time_ms, 500)
        self.assertEqual(sent2[0][1]['fallSegments'], [True, True])

        _, err2 = b2._send_path([{'x': 4.0, 'y': 0.0, 'z': 14.0}], run=True)
        self.assertIsNone(err2)
        self.assertIsNotNone(seen_states[1])
        self.assertTrue(seen_states[1].active)
        self.assertEqual(seen_states[1].fall_time_ms, 500)
        self.assertFalse(b2.fall_state.active)
        self.assertEqual(sent2[1][1]['fallSegments'], [True, False])

    def test_live_run_speed_from_worldstate_0xe2_feeds_solve_path(self):
        # Decode SMSG_FORCE_RUN_SPEED_CHANGE (0x0E2) for guid=9, speed=14.0 (epic mount)
        payload = b'\x01\x09' + struct.pack('<IBf', 7, 0, 14.0)
        ws = replay({
            'session_id': 's_spd',
            'self_guid': '9',
            'capture_complete': True,
            'packets': [{'sequence': 1, 'monotonic_ms': 100, 'opcode': 0x0e2,
                         'payload_base64': base64.b64encode(payload).decode()}],
        })
        self.assertEqual(ws['event_log'][0]['speed'], 14.0)
        self.assertEqual(ws['event_log'][0]['guid'], '9')

        provider = _CliffSurfaceProvider(lambda x, _y: 25.0 if x <= 5.0 else 5.0)
        solver = MotionSolver(provider)
        recorded_speeds = []
        orig_solve = solver.solve_path

        def spy_solve(*args, **kwargs):
            recorded_speeds.append(kwargs.get('run_speed'))
            return orig_solve(*args, **kwargs)

        solver.solve_path = spy_solve
        raw_pts = [{'x': 5.0, 'y': 0.0, 'z': 25.0}, {'x': 6.0, 'y': 0.0, 'z': 5.0}]
        backend, _ = _make_stub_session(solver, [0.0, 0.0, 25.0], run_speed=None, state={
            'self': {'health': 1000, 'max_health': 1000, 'in_combat': False, 'ghost': False},
            'event_log': ws['event_log'],
        })
        self.assertAlmostEqual(resolve_run_speed(backend), 14.0, places=3)
        _, failure = backend._send_path(raw_pts, run=True)
        self.assertIsNone(failure)
        self.assertEqual(recorded_speeds, [14.0])
        # At 14 yd/s over a 20yd drop (~1.44s fall), projectile lands ~20 yd past cliff edge (x ~ 25),
        # much further than at 7.0 yd/s (~15)!
        self.assertGreater(backend.submitted_position[0], 20.0)

    def test_travel_no_duplicate_solve_path_and_projectile_landing_gate(self):
        from agent_wow_travel import travel

        # Cliff at x=10 dropping 16 yards (z=20 -> z=4). Projectile carries far past raw waypoint x=11!
        provider = _CliffSurfaceProvider(lambda x, _y: 20.0 if x <= 10.0 else 4.0)
        solver = MotionSolver(provider)
        solve_calls = []
        orig_solve = solver.solve_path

        def spy_solve(*args, **kwargs):
            solve_calls.append(kwargs)
            return orig_solve(*args, **kwargs)

        solver.solve_path = spy_solve
        backend, sent = _make_stub_session(solver, [0.0, 0.0, 20.0])

        raw_leg_pts = [
            {'x': 5.0, 'y': 0.0, 'z': 20.0},
            {'x': 10.0, 'y': 0.0, 'z': 20.0},
            {'x': 11.0, 'y': 0.0, 'z': 4.0},
        ]
        # Travel along validated_corridor so prepare_return reverse nav is skipped, isolating travel() leg execution.
        corridor = [[0.0, 0.0, 20.0], [5.0, 0.0, 20.0], [10.0, 0.0, 20.0], [11.0, 0.0, 4.0]]
        report = {}
        res = travel(
            backend,
            report=report,
            goal=[20.0, 0.0, 4.0],
            legs=1,
            radius=30.0,
            stop_distance=1.0,
            validated_corridor=corridor,
            batch_distance=7.0,
        )
        # Must call solve_path ONLY ONCE for the leg (no duplicate solve inside travel or _send_path!).
        self.assertEqual(len(solve_calls), 1, f'expected 1 solve_path call, got {len(solve_calls)}')
        self.assertIsNone(res['legs'][0]['failure'], f"projectile landing should pass gate: {res['legs'][0]}")
        # Projectile inertia landed >5yd past raw x=11!
        self.assertGreater(backend.submitted_position[0], 15.0)
        # Verify fallSegments were forwarded and no RPC chunk cut mid-fall.
        fall_rpcs = [p for _, p in sent if p.get('fallSegments')]
        self.assertEqual(len(fall_rpcs), 1)
        self.assertFalse(fall_rpcs[0]['fallSegments'][-1])

        # Also verify a genuine partial/blocked landing far from solver endpoint is STILL rejected!
        backend2, _ = _make_stub_session(solver, [0.0, 0.0, 20.0])
        backend2.rpc = lambda m, p: {'result': {'submittedPosition': [11.0, 0.0, 4.0, 0.0]}}
        res2 = travel(
            backend2,
            report={},
            goal=[20.0, 0.0, 4.0],
            legs=1,
            radius=30.0,
            stop_distance=1.0,
            validated_corridor=corridor,
            batch_distance=7.0,
        )
        self.assertIsNotNone(res2['legs'][0]['failure'])
        self.assertIn('submitted endpoint differs', res2['legs'][0]['failure'])

    def test_prepare_return_and_plan_leg_honor_gravity_env_and_live_speed(self):
        from agent_wow_travel import plan_leg, prepare_return

        recorded = []

        class _SpySolver:
            def solve_path(self, origin, pts, **kwargs):
                recorded.append(kwargs)
                return SolvedTrajectory(
                    points=list(pts),
                    swim_segments=[False] * len(pts),
                    states=['ground'] * len(pts),
                    sources=['map'] * len(pts),
                    fall_segments=[False] * len(pts),
                    end_fall_state=FallState(active=False),
                    summary={},
                )

        backend = SimpleNamespace(
            submitted_position=[0.0, 0.0, 0.0],
            current_position=[0.0, 0.0, 0.0],
            observed_position=[0.0, 0.0, 0.0],
            surface_solver=_SpySolver(),
            allow_swim=False,
            on_transport=False,
            fall_state=None,
            run_speed=11.2,
            _nav=lambda a, b: {'waypoints': [a, [(a[0] + b[0]) / 2, 0.0, 0.0], b]},
            _densify=lambda raw, start, **kw: [
                {'x': float(p[0]), 'y': float(p[1]), 'z': float(p[2])}
                for p in raw['waypoints'][1:]
            ],
        )

        with patch.dict(os.environ, {'AGENT_WOW_GRAVITY': '1'}):
            leg = plan_leg(backend, [10.0, 0.0, 0.0], radius=20.0)
            self.assertIsNotNone(leg)
            self.assertTrue(leg.get('solved'))
            self.assertTrue(recorded[-1]['enable_gravity'])
            self.assertAlmostEqual(recorded[-1]['run_speed'], 11.2)
            prepare_return(backend, [[0.0, 0.0, 0.0]], [{'x': 2.0, 'y': 0.0, 'z': 0.0}, {'x': 4.0, 'y': 0.0, 'z': 0.0}, {'x': 6.0, 'y': 0.0, 'z': 0.0}])
            self.assertTrue(recorded[-1]['enable_gravity'])
            self.assertAlmostEqual(recorded[-1]['run_speed'], 11.2)

        with patch.dict(os.environ, {'AGENT_WOW_GRAVITY': '0'}):
            plan_leg(backend, [10.0, 0.0, 0.0], radius=20.0)
            self.assertFalse(recorded[-1]['enable_gravity'])

    def test_worker_landing_gate_and_long_fall_rechunk_at_landing_points(self):
        import agent_wow_rectangle_worker as worker

        chunk = [{'x': 5.0, 'y': 0.0, 'z': 20.0}, {'x': 6.0, 'y': 0.0, 'z': 4.0}]
        # Fall/projectile segment -> compares against solver predicted landing (x=14.9), NOT chunk[-1] (x=6.0)
        fall_info = {'had_fall': True, 'endpoint': [14.9, 0.0, 4.0]}
        self.assertEqual(worker.expected_landing_endpoint(chunk, fall_info), [14.9, 0.0, 4.0])
        self.assertLessEqual(math.dist([14.92, 0.0, 4.0], worker.expected_landing_endpoint(chunk, fall_info)), 0.1)
        self.assertGreater(math.dist([10.0, 0.0, 4.0], worker.expected_landing_endpoint(chunk, fall_info)), 0.15)
        # Ground segment with bogus XY drift -> strictly compares against chunk[-1]
        ground_info = {'solved': True, 'had_fall': False, 'endpoint': [14.9, 0.0, 4.0]}
        self.assertEqual(worker.expected_landing_endpoint(chunk, ground_info), [6.0, 0.0, 4.0])
        # Ground segment with real .map/vmap Z snap (same XY, dz=-0.38 yd vs Detour voxel) -> accepts snapped Z
        snapped_info = {'solved': True, 'had_fall': False, 'endpoint': [6.0, 0.0, 3.62]}
        self.assertEqual(worker.expected_landing_endpoint(chunk, snapped_info), [6.0, 0.0, 3.62])
        # Ground segment jumping >1.5 yd vertically (wrong floor) -> rejected back to chunk[-1]
        floor_jump_info = {'solved': True, 'had_fall': False, 'endpoint': [6.0, 0.0, 1.5]}
        self.assertEqual(worker.expected_landing_endpoint(chunk, floor_jump_info), [6.0, 0.0, 4.0])

        # Long multi-drop route exceeding bridge 128-pt / 50yd cap: send_solved_follow_path safely
        # re-chunks ONLY at landing points (never cutting at fall=True).
        pts = []
        falls = []
        swims = []
        x = 0.0
        for drop_idx in range(3):
            # 30 falling steps (~25yd 2D, 35yd 3D) + 1 landing step + 5 ground steps
            for step in range(30):
                x += 0.8
                pts.append({'x': x, 'y': 0.0, 'z': 100.0 - drop_idx * 35.0 - step * 1.1})
                falls.append(True)
                swims.append(False)
            x += 0.8
            pts.append({'x': x, 'y': 0.0, 'z': 100.0 - (drop_idx + 1) * 35.0})
            falls.append(False)
            swims.append(False)
            for _ in range(5):
                x += 1.0
                pts.append({'x': x, 'y': 0.0, 'z': 100.0 - (drop_idx + 1) * 35.0})
                falls.append(False)
                swims.append(False)

        class _LongFallSolver:
            def solve_path(self, origin, _pts, **kwargs):
                return SolvedTrajectory(
                    points=pts,
                    swim_segments=swims,
                    states=['falling' if f else 'ground' for f in falls],
                    sources=['gravity' if f else 'map' for f in falls],
                    fall_segments=falls,
                    end_fall_state=FallState(active=False),
                    summary={'fall_events': 3, 'fall_points': 90},
                )

        backend, sent = _make_stub_session(_LongFallSolver(), [0.0, 0.0, 100.0])
        reply, info = send_solved_follow_path(
            backend, [{'x': 1.0, 'y': 0.0, 'z': 100.0}], run=True, target_length=50.0,
        )
        self.assertGreaterEqual(info['subchunks'], 2)
        self.assertTrue(info['had_fall'])
        self.assertEqual(reply['result']['submittedPosition'][:3], [pts[-1]['x'], pts[-1]['y'], pts[-1]['z']])
        for _method, params in sent:
            self.assertLessEqual(len(params['points']), 256)
            fs = params.get('fallSegments')
            if fs:
                self.assertFalse(fs[-1], 're-chunked long fall must cut only at landing points')

    def test_direct_callers_route_through_surface_solver(self):
        from agent_wow_town_service import _walk_town_path
        from agent_wow_retreat import execute as retreat_execute
        from corpse_recovery_run import follow_detour_corridor

        provider = _CliffSurfaceProvider(lambda x, _y: 20.0 if x <= 4.0 else 6.0)
        solver = MotionSolver(provider)

        # 1. town_service._walk_town_path
        b_town, sent_town = _make_stub_session(solver, [0.0, 0.0, 20.0])
        b_town.state = {'self': {'health': 1000, 'max_health': 1000, 'in_combat': False, 'ghost': False},
                        'visible_objects': [], 'errors': [], 'transport_poll': {'caught_up': True}}
        ok, _trav, reason = _walk_town_path(
            b_town,
            [[0.0, 0.0, 20.0], [4.0, 0.0, 20.0], [5.0, 0.0, 17.5]],
            [5.0, 0.0, 17.5],
            self_guid='9',
            phase='to_vendor',
        )
        self.assertTrue(any(p.get('fallSegments') for _, p in sent_town), 'town_service must use surface_solver')
        self.assertNotEqual(reason, 'town_partial_landing')

        # 2. corpse_recovery_run.follow_detour_corridor
        b_corpse, sent_corpse = _make_stub_session(solver, [0.0, 0.0, 20.0])
        moves, landed = follow_detour_corridor(
            b_corpse,
            [[0.0, 0.0, 20.0], [4.0, 0.0, 20.0], [5.0, 0.0, 17.5]],
            phase='ghost_run',
        )
        self.assertTrue(any(p.get('fallSegments') for _, p in sent_corpse), 'corpse_recovery must use surface_solver')
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0]['err'], 0.0)
        self.assertGreater(landed[0], 9.0)

        # 3. agent_wow_retreat.execute
        with tempfile.TemporaryDirectory() as td:
            journal = Path(td) / 'retreat.json'
            obs = {
                'backend': 'pure-network', 'session_id': 's1', 'character': '9', 'map_id': 1,
                'health': 500, 'ghost': False, 'in_combat': True, 'position': [0.0, 0.0, 20.0],
                'context': {'position_evidence': {
                    'current_position_confirmed': True, 'source': 'fresh_server_self_movement',
                    'session_id': 's1', 'movement_sequence': 5, 'login_sequence': 3,
                }},
            }
            sent_ret = []

            class _RetreatBackend:
                surface_solver = solver
                allow_swim = False
                on_transport = False
                fall_state = None
                run_speed = 7.0
                submitted_position = [0.0, 0.0, 20.0]

                def observe(self):
                    return SimpleNamespace(to_dict=lambda: obs)

                def rpc(self, method, params):
                    sent_ret.append((method, dict(params)))
                    if method == 'bridge.follow_path':
                        end = params['points'][-1]
                        return {'result': {'submittedPosition': [end['x'], end['y'], end['z'], 0.0]}}
                    return {'result': {}}

            rep = retreat_execute(
                _RetreatBackend(),
                [[[0.0, 0.0, 20.0], [4.0, 0.0, 20.0], [5.0, 0.0, 17.5]]],
                journal,
            )
            self.assertEqual(rep['status'], 'combat_unresolved')
            self.assertTrue(any(p.get('fallSegments') for m, p in sent_ret if m == 'bridge.follow_path'))

        # 4. Ground .map/vmap Z-snap (-0.35 yd vs Detour voxel height, had_fall=False) must NOT trip landing gates
        snap_solver = MotionSolver(_CliffSurfaceProvider(lambda _x, _y: 38.65))
        b_town_g, _ = _make_stub_session(snap_solver, [0.0, 0.0, 38.65])
        b_town_g.state = {'self': {'health': 1000, 'max_health': 1000, 'in_combat': False, 'ghost': False},
                          'visible_objects': [], 'errors': [], 'transport_poll': {'caught_up': True}}
        ok_g, _trav_g, reason_g = _walk_town_path(
            b_town_g,
            [[0.0, 0.0, 39.0], [5.0, 0.0, 39.0], [10.0, 0.0, 39.0]],
            [10.0, 0.0, 39.0],
            self_guid='9',
            phase='to_vendor',
        )
        self.assertTrue(ok_g, f'ground Z-snap should arrive cleanly, got reason={reason_g}')
        self.assertEqual(reason_g, 'arrived')

        b_corpse_g, _ = _make_stub_session(snap_solver, [0.0, 0.0, 38.65])
        moves_g, landed_g = follow_detour_corridor(
            b_corpse_g,
            [[0.0, 0.0, 39.0], [5.0, 0.0, 39.0], [10.0, 0.0, 39.0]],
            phase='ghost_run',
        )
        self.assertEqual(len(moves_g), 1)
        self.assertEqual(moves_g[0]['err'], 0.0)
        self.assertAlmostEqual(landed_g[2], 38.65, places=3)

    def test_worker_commit_uses_solved_ground_snapped_polyline_and_rejects_off_path(self):
        import agent_wow_rectangle_worker as worker
        from agent_wow_accepted_escape import accepted_prefix
        from agent_wow_rectangle_return import saved_return_suffix

        # Reproduce Ora (GUID 14) Valley of Trials base.out[0..48]:
        # raw Detour voxel Z=39.12517 vs .map ground Z=38.9558 (delta 0.1694 yd > 0.10 yd).
        anchor = [-618.518, -4251.67, 38.718]
        mid_raw = {'x': -606.685, 'y': -4250.81, 'z': 39.010}
        end_raw = {'x': -594.85272, 'y': -4249.95557, 'z': 39.12517}
        chunk = [
            {'x': anchor[0], 'y': anchor[1], 'z': anchor[2]},
            mid_raw,
            end_raw,
        ]
        # Piecewise terrain height: 38.718 at anchor, 38.840 at mid, 38.9558 at end_raw.
        def _vot_ground(x, _y):
            if x < -612.0:
                return 38.718
            if x < -600.0:
                return 38.840
            return 38.9558

        solver = MotionSolver(_CliffSurfaceProvider(_vot_ground))
        backend, _sent = _make_stub_session(solver, anchor)
        reply, solved_info = send_solved_follow_path(
            backend, chunk, run=True, origin=anchor, target_length=50.0,
        )
        actual = list(reply['result']['submittedPosition'][:3])
        self.assertAlmostEqual(actual[2], 38.9558, places=4)
        self.assertGreater(abs(end_raw['z'] - actual[2]), 0.16)

        base_escape = {
            'origin': list(anchor),
            'points': [{'x': anchor[0], 'y': anchor[1], 'z': anchor[2]}],
            'safe_anchor': list(anchor),
        }

        # 1. Without solved_info, raw un-snapped chunk MUST still fail strictly (> 0.1 yd).
        with self.assertRaisesRegex(RuntimeError, 'landing is not on submitted path'):
            worker.commit_accepted_move(base_escape, chunk, reply, actual, solved_info=None)

        # 2. With real solved_info, commit binds against the actual snapped submitted polyline.
        rebound, committed = worker.commit_accepted_move(
            base_escape, chunk, reply, actual, solved_info=solved_info,
        )
        self.assertEqual(len(committed), len(chunk))
        self.assertAlmostEqual(committed[-1]['z'], 38.9558, places=4)
        self.assertEqual(rebound['origin'], actual)
        self.assertEqual(rebound['safe_anchor'], anchor)
        self.assertLessEqual(math.dist([rebound['points'][0]['x'], rebound['points'][0]['y'], rebound['points'][0]['z']], actual), 1e-6)
        self.assertLessEqual(math.dist([rebound['points'][-1]['x'], rebound['points'][-1]['y'], rebound['points'][-1]['z']], anchor), 1e-6)

        # 3. Early stop at mid-chunk snapped point binds ONLY the accepted prefix (no unsent tail).
        mid_actual = [mid_raw['x'], mid_raw['y'], 38.840]
        mid_reply = {'result': {'submittedPosition': [*mid_actual, 0.0]}}
        rebound_mid, _ = worker.commit_accepted_move(
            base_escape, chunk, mid_reply, mid_actual, solved_info=solved_info,
        )
        self.assertEqual(rebound_mid['origin'], mid_actual)
        self.assertFalse(any(math.hypot(p['x'] - end_raw['x'], p['y'] - end_raw['y']) < 0.5 for p in rebound_mid['points']))

        # 4. Truly off-path landings (XY drift or Z mismatch vs solved polyline) MUST still be rejected.
        for bad_actual in (
            [actual[0] + 0.25, actual[1], actual[2]],
            [actual[0], actual[1], actual[2] + 0.15],
        ):
            bad_reply = {'result': {'submittedPosition': [*bad_actual, 0.0]}}
            with self.assertRaisesRegex(RuntimeError, 'landing is not on submitted path'):
                worker.commit_accepted_move(
                    base_escape, chunk, bad_reply, bad_actual, solved_info=solved_info,
                )

        # 5. Un-synced actual vs reply MUST still fail bind_reverse strictly.
        with self.assertRaisesRegex(RuntimeError, 'actual landing differs from accepted prefix'):
            worker.commit_accepted_move(
                base_escape, chunk, reply, [actual[0] + 0.5, actual[1], actual[2]], solved_info=solved_info,
            )

        # 6. Bogus/stale solved_info (XY drift > 0.15 yd, floor jump > 1.5 yd, or wrong point count)
        #    MUST fall back to raw chunk and reject the non-matching landing.
        bogus_xy = {
            'solved': True,
            'had_fall': False,
            'points': [dict(p, x=p['x'] + 1.0) for p in solved_info['points']],
            'endpoint': [actual[0] + 1.0, actual[1], actual[2]],
        }
        self.assertEqual(worker.submitted_path_points(chunk, bogus_xy), chunk)
        bogus_floor = {
            'solved': True,
            'had_fall': False,
            'points': [dict(p, z=p['z'] - 2.0) for p in solved_info['points']],
            'endpoint': [actual[0], actual[1], actual[2] - 2.0],
        }
        self.assertEqual(worker.submitted_path_points(chunk, bogus_floor), chunk)
        bogus_len = {
            'solved': True,
            'had_fall': False,
            'points': solved_info['points'][:-1],
            'endpoint': actual,
        }
        self.assertEqual(worker.submitted_path_points(chunk, bogus_len), chunk)

        # 7. Recording committed points in report['moves'] keeps saved_return_suffix valid.
        search_chunk = [
            {'x': actual[0], 'y': actual[1], 'z': end_raw['z']},
            {'x': actual[0] + 4.0, 'y': actual[1], 'z': end_raw['z']},
        ]
        s_reply, s_info = send_solved_follow_path(
            backend, search_chunk, run=True, origin=actual, target_length=50.0,
        )
        s_actual = list(s_reply['result']['submittedPosition'][:3])
        _reb2, s_committed = worker.commit_accepted_move(
            rebound, search_chunk, s_reply, s_actual, solved_info=s_info,
        )
        fake_report = {
            'moves': [
                {'phase': 'migration', 'origin': anchor, 'points': committed, 'actual': actual},
                {'phase': 'search', 'origin': actual, 'points': s_committed, 'actual': s_actual},
            ],
        }
        fake_base = {'back': [actual, anchor]}
        suffix = saved_return_suffix(fake_report, fake_base, s_actual, accepted_prefix)
        self.assertGreaterEqual(len(suffix), 2)
        self.assertLessEqual(math.dist([suffix[-1]['x'], suffix[-1]['y'], suffix[-1]['z']], anchor), 0.1)

        # 8. Outbound migration / anchor resume goal gate accepts .map-snapped Z (-0.3902 yd)
        #    via expected_solved_endpoint while rejecting bogus XY drift.
        orig_cfg = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *orig_cfg)
        worker.configure(
            'test_vot_resume',
            Path(__file__).resolve().parents[1] / 'data/stages/01_05_durotar_valley_of_trials.json',
            char_guid='14',
        )
        raw_goal = [-511.7998, -4258.19971, 46.01551]
        snapped_goal = [-511.7998, -4258.19971, 45.6253]
        goal_solved = {'solved': True, 'had_fall': False, 'endpoint': snapped_goal}
        pos_box = {'pos': list(anchor)}
        resumed, rec = worker.execute_anchor_retreat_and_resume(
            reason='test_snap_goal',
            kills_so_far=0,
            anchor=anchor,
            goal=raw_goal,
            out_points=[{'x': anchor[0], 'y': anchor[1], 'z': anchor[2]}, {'x': raw_goal[0], 'y': raw_goal[1], 'z': raw_goal[2]}],
            back_points=[{'x': raw_goal[0], 'y': raw_goal[1], 'z': raw_goal[2]}, {'x': anchor[0], 'y': anchor[1], 'z': anchor[2]}],
            deadline=1000.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos_box['pos'],
            drain_fn=lambda: {
                'self': {'level': 1, 'health': 70, 'max_health': 70, 'ghost': False, 'in_combat': False},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [],
            },
            retreat_fn=lambda: None,
            readiness_fn=lambda _lim: True,
            assess_path_fn=lambda *_a: True,
            reset_escape_to_anchor_fn=lambda: None,
            move_out_fn=lambda _pts: (pos_box.__setitem__('pos', list(snapped_goal)) or True),
            rebind_escape_to_back_fn=lambda _h: None,
            inside_fn=lambda _p: True,
            active_attackers_fn=lambda _s: [],
            get_last_solved_info_fn=lambda: goal_solved,
            clock=lambda: 0.0,
            wall_clock=lambda: 0.0,
            sleep=lambda _s: None,
        )
        self.assertTrue(resumed, f'expected snapped goal resume to succeed, got {rec}')
        self.assertEqual(rec['status'], 'resumed')

        # Bogus XY drift on resume goal MUST still abort.
        pos_box['pos'] = list(anchor)
        drifted = [snapped_goal[0] + 1.0, snapped_goal[1], snapped_goal[2]]
        resumed_bad, rec_bad = worker.execute_anchor_retreat_and_resume(
            reason='test_bad_goal',
            kills_so_far=0,
            anchor=anchor,
            goal=raw_goal,
            out_points=[{'x': anchor[0], 'y': anchor[1], 'z': anchor[2]}, {'x': raw_goal[0], 'y': raw_goal[1], 'z': raw_goal[2]}],
            back_points=[{'x': raw_goal[0], 'y': raw_goal[1], 'z': raw_goal[2]}, {'x': anchor[0], 'y': anchor[1], 'z': anchor[2]}],
            deadline=1000.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos_box['pos'],
            drain_fn=lambda: {
                'self': {'level': 1, 'health': 70, 'max_health': 70, 'ghost': False, 'in_combat': False},
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [],
            },
            retreat_fn=lambda: None,
            readiness_fn=lambda _lim: True,
            assess_path_fn=lambda *_a: True,
            reset_escape_to_anchor_fn=lambda: None,
            move_out_fn=lambda _pts: (pos_box.__setitem__('pos', list(drifted)) or True),
            rebind_escape_to_back_fn=lambda _h: None,
            inside_fn=lambda _p: True,
            active_attackers_fn=lambda _s: [],
            get_last_solved_info_fn=lambda: {'solved': True, 'had_fall': False, 'endpoint': drifted},
            clock=lambda: 0.0,
            wall_clock=lambda: 0.0,
            sleep=lambda _s: None,
        )
        self.assertFalse(resumed_bad)
        self.assertEqual(rec_bad['status'], 'aborted_reentry_endpoint')

    def test_field_leash_multi_chunk_retreat_survives_ground_snapped_chunk_seam(self):
        import agent_wow_rectangle_worker as worker

        # Exact ora_vot_1_5_20261226_r2 Move 301 coordinates: Detour Z=38.80844 vs
        # .map ground Z=38.193817 (dz=-0.614623 yd > MAX_VERTICAL_SEAM=0.55 yd).
        start = [-544.11426, -4271.3145, 41.851776]
        chunk_end_detour = [-571.35809, -4260.59717, 38.80844]
        anchor = [-618.518, -4251.67, 38.718]

        leg1 = [
            {
                'x': start[0] + (chunk_end_detour[0] - start[0]) * (i / 21.0),
                'y': start[1] + (chunk_end_detour[1] - start[1]) * (i / 21.0),
                'z': start[2] + (chunk_end_detour[2] - start[2]) * (i / 21.0),
            }
            for i in range(22)
        ]
        leg2 = [
            {
                'x': chunk_end_detour[0] + (anchor[0] - chunk_end_detour[0]) * (i / 35.0),
                'y': chunk_end_detour[1] + (anchor[1] - chunk_end_detour[1]) * (i / 35.0),
                'z': chunk_end_detour[2] + (anchor[2] - chunk_end_detour[2]) * (i / 35.0),
            }
            for i in range(1, 36)
        ]

        # Real .map height dips by -0.614623 yd at chunk_end_detour and matches anchor at anchor.
        def _vot_return_ground(x, _y):
            if x >= start[0]:
                return start[2]
            if x >= chunk_end_detour[0]:
                t = (start[0] - x) / (start[0] - chunk_end_detour[0])
                return start[2] + (38.193817 - start[2]) * t
            t = min(1.0, (chunk_end_detour[0] - x) / (chunk_end_detour[0] - anchor[0]))
            return 38.193817 + (anchor[2] - 38.193817) * t

        solver = MotionSolver(_CliffSurfaceProvider(_vot_return_ground))
        backend, _sent = _make_stub_session(solver, start)
        pos_box = {'pos': list(start)}
        esc_box = {'esc': {'origin': list(start), 'points': leg1 + leg2, 'safe_anchor': list(anchor)}}
        moves = []

        def rpc_fn(method, params):
            if method != 'bridge.follow_path':
                return {'result': {'ok': True}}
            reply, solved_info = send_solved_follow_path(
                backend,
                params['points'],
                run=bool(params.get('run', True)),
                origin=pos_box['pos'],
                target_length=50.0,
            )
            rpc_fn.last_solved_info = solved_info
            return reply

        rpc_fn.last_solved_info = None

        resumed, rec = worker.execute_field_leash_retreat_and_resume(
            reason='test_ora_r2_seam',
            kills_so_far=72,
            anchor=anchor,
            self_guid='14',
            hostile=set(),
            deadline=1000.0,
            stop_requested={'reason': None},
            get_pos=lambda: pos_box['pos'],
            set_pos=lambda p: pos_box.__setitem__('pos', list(p[:3])),
            get_escape=lambda: esc_box['esc'],
            set_escape=lambda e: esc_box.__setitem__('esc', e),
            rpc_fn=rpc_fn,
            drain_fn=lambda: {
                'self': {
                    'level': 4, 'health': 127, 'max_health': 127, 'ghost': False,
                    'in_combat': math.dist(pos_box['pos'], anchor) > 0.25,
                },
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [],
            },
            stream_now_fn=lambda: 0,
            wait_recovery_fn=lambda *_a, **_kw: ('ready', {}),
            inside_fn=lambda _p: False,
            return_to_bounds_fn=lambda: True,
            fallback_anchor_resume_fn=lambda: (False, {'status': 'reached_anchor'}),
            record_move_fn=lambda phase, orig, ch, act: moves.append((phase, orig, ch, act)),
            clock=lambda: 0.0,
            wall_clock=lambda: 0.0,
            sleep=lambda _s: None,
        )
        self.assertFalse(resumed)
        self.assertTrue(rec['reached_anchor'])
        self.assertGreaterEqual(rec['chunks_retreated'], 2)
        self.assertLessEqual(math.dist(pos_box['pos'], anchor), 0.1)
        # Verify the first chunk landed at snapped Z=38.193817 (dz=-0.6146 vs Detour Z=38.80844).
        self.assertAlmostEqual(moves[0][3][2], 38.193817, places=3)


if __name__ == '__main__':
    unittest.main()
