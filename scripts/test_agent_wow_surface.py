"""Unit & real-map integration tests for unified .map + vmaps surface & motion solver."""
import math
from pathlib import Path
import unittest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_wow_liquid import OutdoorLiquidMap, SWIM_DEPTH
from agent_wow_surface import (
    DEFAULT_SWIM_SUBMERSION,
    MotionSolver,
    SurfaceProvider,
    SurfaceSample,
    VMapClient,
    check_path_doors,
    create_default_motion_solver,
    send_solved_follow_path,
)
from agent_wow_worldstate import (
    GAMEOBJECT_TYPE_DOOR,
    GO_STATE_ACTIVE,
    GO_STATE_READY,
    TYPEID_GAMEOBJECT,
)

import os
AC_DATA = Path(r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\data') if os.name == 'nt' else Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data')
AC_MAPS = AC_DATA / 'maps'
AC_VMAPS = AC_DATA / 'vmaps'


class _FakeTerrain:
    def __init__(self, mapping):
        self.mapping = mapping

    def terrain_sample(self, x, y):
        return self.mapping.get((round(x, 2), round(y, 2)))


class _FakeVMap:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = 0

    def query_heights(self, map_id, points, *, z_offset=0.6, max_dist=6.0):
        self.calls += 1
        out = []
        for x, y, _z in points:
            out.append(self.mapping.get((round(x, 2), round(y, 2)), {'hit': False}))
        return out

    def close(self):
        pass


class SurfaceMotionSolverUnitTests(unittest.TestCase):
    def test_map_ground_snap_removes_detour_float(self):
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (10.0, 20.0): {'ground_z': 38.718, 'normal_z': 0.999, 'slope_deg': 2.5,
                           'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        solved = solver.solve_path([9.0, 20.0, 38.718], [{'x': 10.0, 'y': 20.0, 'z': 38.941}])
        self.assertAlmostEqual(solved.points[0]['z'], 38.718, places=4)
        self.assertEqual(solved.sources, ['map'])
        self.assertEqual(solved.states, ['ground'])
        self.assertEqual(provider.vmap.calls, 1)  # Single batch IPC call!

    def test_bridge_vmap_wins_over_terrain_and_water_below(self):
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (50.0, 60.0): {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                           'liquid_z': 13.0, 'liquid_kind': 1, 'water_depth': 3.0},
        })
        provider.vmap = _FakeVMap({
            (50.0, 60.0): {'hit': True, 'z': 16.45, 'normal_z': 1.0, 'slope_deg': 0.0, 'model': 'Bridge.wmo'},
        })
        solver = MotionSolver(provider)
        solved = solver.solve_path([49.0, 60.0, 16.5], [{'x': 50.0, 'y': 60.0, 'z': 16.70}], allow_swim=True)
        self.assertAlmostEqual(solved.points[0]['z'], 16.45, places=4)
        self.assertEqual(solved.sources, ['vmap'])
        self.assertEqual(solved.states, ['ground'])
        self.assertEqual(solved.swim_segments, [False])

    def test_ceiling_above_window_is_rejected(self):
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (10.0, 10.0): {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                           'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        # Roof at z=12.0 is > ref_z + 0.65 (10.2 + 0.65 = 10.85), so must be rejected!
        provider.vmap = _FakeVMap({
            (10.0, 10.0): {'hit': True, 'z': 12.0, 'normal_z': 1.0, 'slope_deg': 0.0, 'model': 'Roof.wmo'},
        })
        solver = MotionSolver(provider)
        solved = solver.solve_path([9.0, 10.0, 10.0], [{'x': 10.0, 'y': 10.0, 'z': 10.2}])
        self.assertAlmostEqual(solved.points[0]['z'], 10.0, places=4)
        self.assertEqual(solved.sources, ['map'])

    def test_shallow_wade_snaps_to_riverbed_and_deep_swim_submerges(self):
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (1.0, 0.0): {'ground_z': 366.83, 'normal_z': 1.0, 'slope_deg': 0.0,
                         'liquid_z': 367.80, 'liquid_kind': 1, 'water_depth': 0.97},
            (2.0, 0.0): {'ground_z': 366.08, 'normal_z': 1.0, 'slope_deg': 0.0,
                         'liquid_z': 368.00, 'liquid_kind': 1, 'water_depth': 1.92},
        })
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        solved = solver.solve_path(
            [0.0, 0.0, 367.0],
            [
                {'x': 1.0, 'y': 0.0, 'z': 368.01},  # shallow water: Detour floated above surface
                {'x': 2.0, 'y': 0.0, 'z': 368.52},  # deep water: Detour floated +0.52 above surface
            ],
            allow_swim=True,
        )
        # Shallow water: feet on riverbed (366.83), not swimming
        self.assertAlmostEqual(solved.points[0]['z'], 366.83, places=3)
        self.assertEqual(solved.states[0], 'wade')
        self.assertFalse(solved.swim_segments[0])
        # Deep water: submerged below liquid surface (368.00 - 1.15 = 366.85), swimming
        self.assertAlmostEqual(solved.points[1]['z'], 368.00 - DEFAULT_SWIM_SUBMERSION, places=3)
        self.assertEqual(solved.states[1], 'swim')
        self.assertTrue(solved.swim_segments[1])

    def test_barrel_or_prop_above_terrain_is_not_pulled_into_ground(self):
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (-633.21, -4226.86): {'ground_z': 38.135, 'normal_z': 1.0, 'slope_deg': 0.0,
                                  'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        # Thin center ray misses barrel edge (vmap=None), while Detour walks over barrel at +1.01 yd
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        solved = solver.solve_path([-632.8, -4226.5, 38.6], [{'x': -633.21, 'y': -4226.86, 'z': 39.144}])
        self.assertAlmostEqual(solved.points[0]['z'], 39.144, places=3)
        self.assertEqual(solved.sources, ['fallback_nav'])

    def test_fall_rejects_navigation_height_without_a_physical_floor(self):
        solver = MotionSolver(SurfaceProvider(map_id=1))
        with self.assertRaisesRegex(ValueError, 'unverified navigation height'):
            solver.solve_fall_segment([0, 0, 10], [0, 0, 8])

    def test_phase2_gravity_ledge_drop_parabolic_landing_no_penetration(self):
        provider = SurfaceProvider(map_id=1)
        # Ledge at z=20.0 drops sharply to ground at z=16.0 over 0.8 yd horizontal
        class _StepTerrain:
            def terrain_sample(self, x, y):
                gz = 20.0 if x < 0.2 else 16.0
                return {'ground_z': gz, 'normal_z': 1.0, 'slope_deg': 0.0,
                        'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0}
        provider.terrain = _StepTerrain()
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        solved = solver.solve_path(
            [0.0, 0.0, 20.0],
            [{'x': 0.8, 'y': 0.0, 'z': 16.0}],
            enable_gravity=True,
        )
        self.assertEqual(solved.summary['fall_events'], 1)
        self.assertGreater(solved.summary['fall_points'], 3)
        # Monotonically descending and never penetrates below ground (16.0)
        zs = [p['z'] for p in solved.points]
        self.assertTrue(all(a >= b for a, b in zip(zs, zs[1:])))
        self.assertAlmostEqual(zs[-1], 16.0, places=4)
        self.assertEqual(solved.states[-1], 'ground')
        self.assertFalse(solved.fall_segments[-1])
        self.assertTrue(any(solved.fall_segments[:-1]))
        self.assertEqual([e['kind'] for e in solved.events], ['fall_start', 'fall_land'])
        self.assertFalse(solved.end_fall_state.active)

    def test_phase2_gravity_drop_into_deep_water_triggers_enter_swim(self):
        provider = SurfaceProvider(map_id=1)
        class _WaterDropTerrain:
            def terrain_sample(self, x, y):
                if x < 0.1:
                    return {'ground_z': 18.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                            'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0}
                return {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                        'liquid_z': 15.0, 'liquid_kind': 1, 'water_depth': 5.0}
        provider.terrain = _WaterDropTerrain()
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        # Dry ledge (x=0, z=18) -> deep water (x=0.6, liquid=15) via solve_path directly!
        solved = solver.solve_path(
            [0.0, 0.0, 18.0],
            [{'x': 0.6, 'y': 0.0, 'z': 15.0}],
            allow_swim=True,
            enable_gravity=True,
        )
        self.assertEqual([e['kind'] for e in solved.events], ['fall_start', 'enter_swim'])
        self.assertFalse(solved.end_fall_state.active)
        self.assertTrue(any(solved.fall_segments[:-1]))
        self.assertFalse(solved.fall_segments[-1])
        self.assertEqual(solved.states[-1], 'swim')
        self.assertTrue(solved.swim_segments[-1])
        self.assertAlmostEqual(solved.points[-1]['z'], 15.0 - DEFAULT_SWIM_SUBMERSION, places=3)

    def test_jump_in_place_reaches_apex_and_lands_cleanly(self):
        provider = SurfaceProvider(map_id=1)
        class _FlatTerrain:
            def terrain_sample(self, x, y):
                return {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                        'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0}
        provider.terrain = _FlatTerrain()
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        j = solver.solve_jump_trajectory([5.0, 5.0, 10.0], xy_speed=0.0)
        # WoW exact jump apex: v0^2 / (2g) = 7.9555^2 / 38.582 = 1.640 yd (exact trapezoidal integration!)
        self.assertGreater(j.summary['apex_gain'], 1.60)
        self.assertLess(j.summary['apex_gain'], 1.66)
        self.assertEqual(j.summary['land_kind'], 'fall_land')
        self.assertAlmostEqual(j.points[-1]['z'], 10.0, places=4)
        self.assertFalse(j.fall_segments[-1])
        self.assertFalse(j.end_fall_state.active)

    def test_jump_running_forward_and_into_water(self):
        provider = SurfaceProvider(map_id=1)
        class _ShoreTerrain:
            def terrain_sample(self, x, y):
                if x < 2.5:
                    return {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                            'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0}
                return {'ground_z': 4.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                        'liquid_z': 9.5, 'liquid_kind': 1, 'water_depth': 5.5}
        provider.terrain = _ShoreTerrain()
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        j = solver.solve_jump_trajectory([0.0, 0.0, 10.0], heading=0.0, xy_speed=7.0, allow_swim=True)
        self.assertGreater(j.points[-1]['x'], 2.5)
        self.assertEqual(j.summary['land_kind'], 'enter_swim')
        self.assertEqual(j.states[-1], 'swim')
        self.assertAlmostEqual(j.points[-1]['z'], 9.5 - DEFAULT_SWIM_SUBMERSION, places=3)

    def test_high_cliff_fall_anti_tunneling_and_bridge_step_limit(self):
        provider = SurfaceProvider(map_id=1)
        class _CliffTerrain:
            def terrain_sample(self, x, y):
                return {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                        'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0}
        provider.terrain = _CliffTerrain()
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        # 25-yard high cliff drop (z=35 -> z=10): reaches high vz, must NOT tunnel and every |dz| <= 3.0
        steps, end_st, ev = solver.solve_fall_segment([0.0, 0.0, 35.0], [1.0, 0.0, 10.0])
        self.assertIsNotNone(ev)
        self.assertEqual(ev['kind'], 'fall_land')
        self.assertFalse(end_st.active)
        self.assertAlmostEqual(steps[-1]['z'], 10.0, places=4)
        prev_z = 35.0
        for st in steps:
            self.assertLessEqual(abs(st['z'] - prev_z), 3.0)
            self.assertGreaterEqual(st['z'], 10.0 - 1e-5)
            prev_z = st['z']

    def test_fall_state_persists_across_rpc_split_without_reset(self):
        provider = SurfaceProvider(map_id=1)
        class _DeepTerrain:
            def terrain_sample(self, x, y):
                return {'ground_z': 0.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                        'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0}
        provider.terrain = _DeepTerrain()
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        # First RPC truncated at 0.3s mid-air
        steps1, mid_st, ev1 = solver.solve_fall_segment([0.0, 0.0, 30.0], [0.5, 0.0, 0.0], max_fall_seconds=0.3)
        self.assertIsNone(ev1)
        self.assertTrue(mid_st.active)
        self.assertLess(mid_st.vz, -4.0)
        self.assertGreater(mid_st.fall_time_ms, 200)
        # Second RPC resumes from mid_st without resetting vz or fall_time_ms
        steps2, end_st, ev2 = solver.solve_fall_segment(
            [steps1[-1]['x'], steps1[-1]['y'], steps1[-1]['z']],
            [1.0, 0.0, 0.0],
            initial_state=mid_st,
        )
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2['kind'], 'fall_land')
        self.assertFalse(end_st.active)
        self.assertGreater(ev2['fall_time_ms'], mid_st.fall_time_ms)
        self.assertAlmostEqual(steps2[-1]['z'], 0.0, places=4)

    def test_walkable_uphill_and_downhill_slopes_stay_grounded_without_false_fall(self):
        provider = SurfaceProvider(map_id=1)
        # 30-degree hill: rises x=0..10 (z=10..15.77), descends x=10..20 (z=15.77..10)
        tan30 = math.tan(math.radians(30.0))
        class _HillTerrain:
            def terrain_sample(self, x, y):
                gz = 10.0 + (x * tan30 if x <= 10.0 else (20.0 - x) * tan30)
                return {'ground_z': gz, 'normal_z': math.cos(math.radians(30.0)), 'slope_deg': 30.0,
                        'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0}
        provider.terrain = _HillTerrain()
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        pts = [{'x': float(x), 'y': 0.0, 'z': 10.0 + (x * tan30 if x <= 10 else (20 - x) * tan30) + 0.25}
               for x in range(1, 21)]
        solved = solver.solve_path([0.0, 0.0, 10.0], pts, enable_gravity=True)
        self.assertEqual(solved.summary['fall_events'], 0)
        self.assertEqual(solved.summary['steep_count'], 0)
        self.assertTrue(all(s == 'ground' for s in solved.states))
        self.assertTrue(all(src == 'map' for src in solved.sources))

    def test_full_water_roundtrip_dry_wade_swim_wade_dry(self):
        provider = SurfaceProvider(map_id=1)
        # Gentle bank: dry (0, 5), shallow wade (1, 4), deep swim (2, 3)
        profile = {
            0.0: (10.2, None, 0.0),
            1.0: (9.5, 10.0, 0.5),
            2.0: (7.5, 10.0, 2.5),
            3.0: (7.5, 10.0, 2.5),
            4.0: (9.5, 10.0, 0.5),
            5.0: (10.2, None, 0.0),
        }
        class _PoolTerrain:
            def terrain_sample(self, x, y):
                k = min(profile.keys(), key=lambda pk: abs(pk - x))
                gz, lz, wd = profile[k]
                return {'ground_z': gz, 'normal_z': 1.0, 'slope_deg': 0.0,
                        'liquid_z': lz, 'liquid_kind': 1 if lz else None, 'water_depth': wd}
        provider.terrain = _PoolTerrain()
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        pts = [
            {'x': 1.0, 'y': 0.0, 'z': 10.1},
            {'x': 2.0, 'y': 0.0, 'z': 10.2},
            {'x': 3.0, 'y': 0.0, 'z': 10.2},
            {'x': 4.0, 'y': 0.0, 'z': 10.1},
            {'x': 5.0, 'y': 0.0, 'z': 10.4},
        ]
        solved = solver.solve_path([0.0, 0.0, 10.2], pts, allow_swim=True, enable_gravity=True)
        self.assertEqual(solved.states, ['wade', 'swim', 'swim', 'wade', 'ground'])
        self.assertAlmostEqual(solved.points[0]['z'], 9.5, places=3)  # wade on riverbed
        self.assertAlmostEqual(solved.points[1]['z'], 10.0 - DEFAULT_SWIM_SUBMERSION, places=3)  # swim submerged
        self.assertAlmostEqual(solved.points[3]['z'], 9.5, places=3)  # wade on riverbed exiting
        self.assertAlmostEqual(solved.points[4]['z'], 10.2, places=3)  # dry ground
        self.assertEqual(solved.swim_segments[0], False)
        self.assertEqual(solved.swim_segments[1], True)
        self.assertEqual(solved.swim_segments[2], True)
        self.assertEqual(solved.swim_segments[4], False)

    def test_foot_rim_perimeter_ray_catches_low_crate_edge(self):
        provider = SurfaceProvider(map_id=1, foot_radius=0.35)
        provider.terrain = _FakeTerrain({
            (10.0, 10.0): {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                           'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        # Center ray at (10.0, 10.0) misses the 0.50-yd low crate, while foot-rim ray at (10.35, 10.0) hits it!
        provider.vmap = _FakeVMap({
            (10.35, 10.0): {'hit': True, 'z': 10.50, 'normal_z': 1.0, 'slope_deg': 0.0, 'model': 'LowCrate.m2'},
        })
        solver = MotionSolver(provider)
        solved = solver.solve_path([9.5, 10.0, 10.2], [{'x': 10.0, 'y': 10.0, 'z': 10.52}])
        self.assertAlmostEqual(solved.points[0]['z'], 10.50, places=3)
        self.assertEqual(solved.sources, ['vmap'])

    def test_transport_guard_suspends_static_snap_and_gravity(self):
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (100.0, 200.0): {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                             'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        # Riding a zeppelin/elevator at z=120.0 far above bare terrain z=10.0
        solved = solver.solve_path(
            [99.0, 200.0, 120.0],
            [{'x': 100.0, 'y': 200.0, 'z': 120.0}],
            enable_gravity=True,
            on_transport=True,
        )
        self.assertAlmostEqual(solved.points[0]['z'], 120.0, places=4)
        self.assertEqual(solved.states, ['transport'])
        self.assertEqual(solved.sources, ['transport'])
        self.assertEqual(solved.summary['fall_events'], 0)

    def test_steep_climb_is_detected(self):
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (1.0, 0.0): {'ground_z': 11.4, 'normal_z': math.cos(math.radians(55.0)), 'slope_deg': 55.0,
                         'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        # 55-deg slope exceeds real WoW client ~50-deg climb limit (even though mmaps allows 60 deg)
        solved = solver.solve_path([0.0, 0.0, 10.0], [{'x': 1.0, 'y': 0.0, 'z': 11.5}])
        self.assertEqual(solved.summary['steep_count'], 1)
        self.assertGreater(solved.steep_steps[0]['step_slope_deg'], 50.0)
        with self.assertRaises(ValueError):
            solver.solve_path([0.0, 0.0, 10.0], [{'x': 1.0, 'y': 0.0, 'z': 11.5}], reject_steep_climb=True)

    def test_midpoint_steep_climb_detected_by_g06(self):
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (0.0, 0.0): {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                         'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
            (1.0, 0.0): {'ground_z': 11.3, 'normal_z': math.cos(math.radians(65.0)), 'slope_deg': 65.0,
                         'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
            (2.0, 0.0): {'ground_z': 10.2, 'normal_z': 1.0, 'slope_deg': 0.0,
                         'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        provider.vmap = _FakeVMap({})
        solver = MotionSolver(provider)
        solved = solver.solve_path([0.0, 0.0, 10.0], [{'x': 2.0, 'y': 0.0, 'z': 10.2}])
        self.assertEqual(solved.summary['steep_count'], 1)
        self.assertTrue(solved.steep_steps[0]['midpoint'])
        with self.assertRaises(ValueError):
            solver.solve_path([0.0, 0.0, 10.0], [{'x': 2.0, 'y': 0.0, 'z': 10.2}], reject_steep_climb=True)

    def test_vmap_steep_slope_triggers_sliding(self):
        # Landing on a >50-deg vmap rock/roof slope must trigger SLIDING down to standable ground.
        class _SlopedVMap:
            def available(self):
                return True
            def query_heights(self, map_id, queries, **_kw):
                out = []
                for x, y, _z in queries:
                    if x <= 1.2:
                        # Steep 65-deg vmap face sloping down toward +X
                        vz = 14.0 - (x - 0.5) * 2.15
                        out.append({'hit': True, 'z': vz, 'normal_z': math.cos(math.radians(65.0)), 'slope_deg': 65.0, 'model': 'rock.wmo'})
                    elif x <= 2.2:
                        out.append({'hit': True, 'z': 12.2, 'normal_z': 1.0, 'slope_deg': 10.0, 'model': 'rock.wmo'})
                    else:
                        out.append({'hit': False})
                return out

        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (0.0, 0.0): {'ground_z': 10.0, 'normal_z': 1.0, 'slope_deg': 0.0, 'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        provider.vmap = _SlopedVMap()
        solver = MotionSolver(provider)
        steps, st, ev = solver.solve_fall_segment([0.5, 0.0, 15.0], [2.0, 0.0, 12.2], xy_speed=0.0, initial_vz=-1.0)
        self.assertIsNotNone(ev)
        self.assertGreater(ev.get('slid_steps', 0), 0)
        self.assertTrue(any(s['state'] == 'sliding' and s['source'] == 'vmap' for s in steps))
        self.assertFalse(steps[-1]['falling'])
        self.assertFalse(st.active)

    def test_all_race_swim_profiles_adapt_to_collision_height(self):
        from agent_wow_surface import swim_profile_for_character
        gnome_d, gnome_s = swim_profile_for_character(race=7, gender=0)
        orc_d, orc_s = swim_profile_for_character(race=2, gender=0)
        tauren_d, tauren_s = swim_profile_for_character(race=6, gender=0)
        # Gnome DBC: CollisionHeight=1.056 * displayInfo.scale=1.15 = 1.2144 -> 0.75 * 1.2144 = 0.9108 (Unit.cpp:17158,4470)
        self.assertAlmostEqual(gnome_d, 0.9108, places=4)
        self.assertAlmostEqual(orc_d, 1.5232, places=3)
        self.assertGreater(tauren_d, orc_d)
        self.assertGreater(gnome_s, gnome_d)
        self.assertGreater(orc_s, orc_d)
        # In 1.2-yd deep water: Gnome swims cleanly at surface while Orc still wades on riverbed!
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FakeTerrain({
            (1.0, 0.0): {'ground_z': 8.8, 'normal_z': 1.0, 'slope_deg': 0.0,
                         'liquid_z': 10.0, 'liquid_kind': 1, 'water_depth': 1.2},
            (0.5, 0.0): {'ground_z': 8.8, 'normal_z': 1.0, 'slope_deg': 0.0,
                         'liquid_z': 10.0, 'liquid_kind': 1, 'water_depth': 1.2},
        })
        provider.vmap = _FakeVMap({})
        gnome_solver = MotionSolver(provider, swim_depth=gnome_d, swim_submersion=gnome_s)
        orc_solver = MotionSolver(provider, swim_depth=orc_d, swim_submersion=orc_s)
        g_sol = gnome_solver.solve_path([0.0, 0.0, 9.5], [{'x': 1.0, 'y': 0.0, 'z': 8.8}], allow_swim=True)
        o_sol = orc_solver.solve_path([0.0, 0.0, 9.5], [{'x': 1.0, 'y': 0.0, 'z': 8.8}], allow_swim=True)
        self.assertEqual(g_sol.states, ['swim'])
        self.assertEqual(g_sol.swim_segments, [True])
        self.assertAlmostEqual(g_sol.points[0]['z'], 10.0 - gnome_s, places=3)
        self.assertEqual(o_sol.states, ['wade'])
        self.assertEqual(o_sol.swim_segments, [False])
        self.assertAlmostEqual(o_sol.points[0]['z'], 8.8, places=3)


@unittest.skipUnless(AC_MAPS.exists() and AC_VMAPS.exists(), 'Local AzerothCore maps/vmaps required')
class RealAzerothCoreSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.solver = create_default_motion_solver(1, maps_dir=AC_MAPS, vmaps_dir=AC_VMAPS)

    @classmethod
    def tearDownClass(cls):
        if cls.solver is not None:
            cls.solver.surface.close()

    def test_orc_birth_spawn_outdoor_map_precision(self):
        self.assertIsNotNone(self.solver)
        # Detour returns z=38.941060 (+0.223 yd float); DB true Z is 38.718000
        solved = self.solver.solve_path(
            [-618.518, -4251.67, 38.718],
            [{'x': -618.518, 'y': -4251.67, 'z': 38.94106}],
        )
        self.assertEqual(solved.sources, ['map'])
        self.assertAlmostEqual(solved.points[0]['z'], 38.718, delta=0.002)

    def test_razor_hill_inn_indoor_vmap_precision(self):
        self.assertIsNotNone(self.solver)
        self.assertIsNotNone(self.solver.surface.vmap)
        # Inside Razor Hill Inn (Orcinn.wmo) with simulated +0.25 yd Detour float
        solved = self.solver.solve_path(
            [340.36, -4686.29, 16.45],
            [{'x': 340.36, 'y': -4686.29, 'z': 16.70}],
        )
        self.assertEqual(solved.sources, ['vmap'])
        self.assertAlmostEqual(solved.points[0]['z'], 16.4578, delta=0.01)

    def test_run_off_ledge_uses_true_horizontal_projectile_inertia(self):
        self.assertIsNotNone(self.solver)
        # Running straight off the Durotar pit rim at 7 yd/s (NO jump) must fly out horizontally
        # over the steep wall (horizontal travel > 4 yd) and land cleanly in the flat pit center!
        st = [-426.756, -4257.676, 49.574]
        ux, uy = math.cos(5.623), math.sin(5.623)
        raw_pts = []
        for i in range(1, 22):
            px, py = st[0] + ux * i * 0.5, st[1] + uy * i * 0.5
            t = self.solver.surface.terrain.terrain_sample(px, py)
            raw_pts.append({'x': px, 'y': py, 'z': t['ground_z']})
        r = self.solver.solve_path(st, raw_pts, enable_gravity=True)
        # Must emit exactly 1 fall_start and 1 fall_land (airborne-passed old points skipped!)
        self.assertEqual([e['kind'] for e in r.events], ['fall_start', 'fall_land'])
        land_ev = r.events[1]
        fall_start_idx = r.events[0]['index']
        lip = r.points[max(0, fall_start_idx - 1)]
        horiz_flight = math.hypot(land_ev['pos'][0] - lip['x'], land_ev['pos'][1] - lip['y'])
        self.assertGreater(horiz_flight, 4.0)  # True horizontal projectile, NOT hugging the wall!
        t_end = self.solver.surface.terrain.terrain_sample(land_ev['pos'][0], land_ev['pos'][1])
        self.assertLessEqual(t_end['slope_deg'], 50.0)

    def test_high_speed_impact_on_77deg_cliff_wall_slides_to_bottom(self):
        j = self.solver.solve_jump_trajectory([1413.74, -4125.341, 129.764], heading=0.0, xy_speed=7.0, allow_swim=True)
        land = j.events[-1]
        self.assertEqual(land['kind'], 'fall_land')
        self.assertGreater(land.get('slid_steps', 0), 0)
        self.assertEqual(sum(j.fall_step_ms), land['fall_time_ms'])
        for i, mode in enumerate(j.states[:-1]):
            if mode == 'sliding':
                dx = j.points[i+1]['x'] - j.points[i]['x']
                dy = j.points[i+1]['y'] - j.points[i]['y']
                self.assertLessEqual(math.hypot(dx, dy)*1000 / j.fall_step_ms[i+1], 14.001)
        end = j.points[-1]
        t_end = self.solver.surface.terrain.terrain_sample(end['x'], end['y'])
        self.assertIsNotNone(t_end)
        self.assertLessEqual(t_end['slope_deg'], 50.0)

    def test_durotar_pit_jump_slides_off_steep_slope_to_flat_bottom(self):
        self.assertIsNotNone(self.solver)
        # Real Durotar pit: landing at (-421.31, -4261.91) has 56.45-deg slope (> 50 deg),
        # so character must slide down to flat bottom (slope <= 50 deg, z ~ 42.68)!
        j = self.solver.solve_jump_trajectory([-428.494, -4256.327, 49.864], heading=5.623, xy_speed=7.0)
        self.assertEqual(j.summary['land_kind'], 'fall_land')
        self.assertIn('sliding', j.states)
        self.assertGreater(j.events[-1].get('slid_steps', 0), 0)
        end = j.points[-1]
        t_end = self.solver.surface.terrain.terrain_sample(end['x'], end['y'])
        self.assertLessEqual(t_end['slope_deg'], 50.0)

    def test_orgrimmar_entrance_ramp_vmap_and_los(self):
        self.assertIsNotNone(self.solver)
        solved = self.solver.solve_path(
            [1629.36, -4373.39, 31.48],
            [{'x': 1629.36, 'y': -4373.39, 'z': 31.75}],
        )
        self.assertEqual(solved.sources, ['vmap'])
        self.assertAlmostEqual(solved.points[0]['z'], 31.4821, delta=0.01)
        # Bonus LoS check: clear short horizontal line vs blocked through wall/floor
        los_clear = self.solver.surface.vmap.line_of_sight(
            1, (1629.36, -4373.39, 32.5), (1631.36, -4373.39, 32.5))
        self.assertTrue(los_clear)


class DynamicDoorGuardPathTests(unittest.TestCase):
    def _make_door_obj(self, guid: str, xyz: tuple[float, float, float], *, closed: bool) -> dict:
        return {
            'guid': guid,
            'type_id': TYPEID_GAMEOBJECT,
            'entry': 176594,
            'display_id': 1189,
            'go_type': GAMEOBJECT_TYPE_DOOR,
            'go_state': GO_STATE_READY if closed else GO_STATE_ACTIVE,
            'go_state_name': 'ready' if closed else 'active',
            'go_flags': 0,
            'go_locked': False,
            'go_destroyed': False,
            'scale_x': 1.0,
            'is_door': True,
            'is_closed_door': closed,
            'movement': {'position_xyzo': [xyz[0], xyz[1], xyz[2], 0.0]},
        }

    def test_closed_door_blocks_and_open_door_allows_without_touching_vmap(self):
        provider = SurfaceProvider(map_id=0)
        provider.terrain = _FakeTerrain({
            (5.0, 0.0): {'ground_z': 40.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                         'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
            (10.0, 0.0): {'ground_z': 40.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                          'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        fake_vmap = _FakeVMap({})
        provider.vmap = fake_vmap
        solver = MotionSolver(provider)

        origin = [0.0, 0.0, 40.0]
        pts = [{'x': 10.0, 'y': 0.0, 'z': 40.0}]
        closed_world = {'visible_objects': [self._make_door_obj('44816', (5.0, 0.2, 40.0), closed=True)]}
        open_world = {'visible_objects': [self._make_door_obj('44816', (5.0, 0.2, 40.0), closed=False)]}

        # Pure path-door helper never touches VMap.
        blocked_segs = check_path_doors(origin, pts, closed_world)
        self.assertEqual(len(blocked_segs), 1)
        self.assertEqual(blocked_segs[0]['blockers'][0]['guid'], '44816')
        self.assertEqual(blocked_segs[0]['source'], 'worldstate_gameobject')
        self.assertEqual(check_path_doors(origin, pts, open_world), [])
        self.assertEqual(fake_vmap.calls, 0)

        # solve_path with reject_closed_doors=True refuses before touching VMap!
        with self.assertRaises(ValueError) as ctx:
            solver.solve_path(origin, pts, closed_doors=closed_world, reject_closed_doors=True)
        self.assertIn('44816', str(ctx.exception))
        self.assertEqual(fake_vmap.calls, 0)

        # solve_path with reject_closed_doors=False flags door_blocks and events cleanly.
        flagged = solver.solve_path(origin, pts, closed_doors=closed_world)
        self.assertEqual(len(flagged.door_blocks), 1)
        self.assertTrue(flagged.summary['door_blocked'])
        self.assertEqual(flagged.summary['door_block_count'], 1)
        self.assertTrue(any(ev.get('kind') == 'closed_door_blocked' for ev in flagged.events))
        self.assertEqual(fake_vmap.calls, 1)

        # Open door allows solve_path cleanly even with reject_closed_doors=True.
        allowed = solver.solve_path(origin, pts, closed_doors=open_world, reject_closed_doors=True)
        self.assertEqual(allowed.door_blocks, [])
        self.assertFalse(allowed.summary['door_blocked'])
        self.assertEqual(allowed.summary['door_block_count'], 0)
        self.assertAlmostEqual(allowed.points[0]['z'], 40.0, places=4)

        # Legacy callers (closed_doors=None) stay 100% unchanged.
        legacy = solver.solve_path(origin, pts)
        self.assertEqual(legacy.door_blocks, [])
        self.assertFalse(legacy.summary['door_blocked'])

    def test_send_solved_follow_path_refuses_closed_door_before_rpc_or_vmap(self):
        provider = SurfaceProvider(map_id=0)
        provider.terrain = _FakeTerrain({
            (5.0, 0.0): {'ground_z': 40.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                         'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
            (10.0, 0.0): {'ground_z': 40.0, 'normal_z': 1.0, 'slope_deg': 0.0,
                          'liquid_z': None, 'liquid_kind': None, 'water_depth': 0.0},
        })
        fake_vmap = _FakeVMap({})
        provider.vmap = fake_vmap
        solver = MotionSolver(provider)

        class _FakeBackend:
            def __init__(self, state):
                self.surface_solver = solver
                self.state = state
                self.submitted_position = [0.0, 0.0, 40.0, 0.0]
                self.fall_state = None
                self.rpc_calls = []

            def rpc(self, method, params):
                self.rpc_calls.append((method, params))
                return {'result': {'submittedPosition': [10.0, 0.0, 40.0, 0.0]}}

        closed_backend = _FakeBackend({'visible_objects': [self._make_door_obj('44816', (5.0, 0.0, 40.0), closed=True)]})
        reply, meta = send_solved_follow_path(
            closed_backend,
            [{'x': 10.0, 'y': 0.0, 'z': 40.0}],
            reject_closed_doors=True,
        )
        self.assertEqual(reply.get('error'), 'closed_door_blocked')
        self.assertEqual(meta['subchunks'], 0)
        self.assertEqual(len(meta['door_blocks']), 1)
        self.assertEqual(closed_backend.rpc_calls, [])
        self.assertEqual(fake_vmap.calls, 0)

        open_backend = _FakeBackend({'visible_objects': [self._make_door_obj('44816', (5.0, 0.0, 40.0), closed=False)]})
        reply_open, meta_open = send_solved_follow_path(
            open_backend,
            [{'x': 10.0, 'y': 0.0, 'z': 40.0}],
            reject_closed_doors=True,
        )
        self.assertNotIn('error', reply_open)
        self.assertEqual(meta_open['subchunks'], 1)
        self.assertEqual(meta_open['door_blocks'], [])
        self.assertEqual(len(open_backend.rpc_calls), 1)

    def test_slide_blocked_by_vmap_obstacle_rejects_wall_phasing(self):
        """A steep-slope slide hitting a solid M2/WMO wall (LoS=False) must fail closed, never phase inside."""
        # Steep 55-deg slope descending along +X (dz/dx = -tan(55 deg) ~= -1.428)
        class _SteepSlopeTerrain:
            def terrain_sample(self, x, y):
                z = 150.0 - 1.428 * max(0.0, float(x))
                # Flatten below x=12 so an unblocked slide can land cleanly
                slope = 55.0 if float(x) < 12.0 else 10.0
                if float(x) >= 12.0:
                    z = 150.0 - 1.428 * 12.0
                return {
                    'ground_z': z,
                    'normal_z': math.cos(math.radians(slope)),
                    'slope_deg': slope,
                    'liquid_z': None,
                    'liquid_kind': None,
                    'water_depth': 0.0,
                }

        provider = SurfaceProvider(map_id=1)
        provider.terrain = _SteepSlopeTerrain()
        # Mock LoS that blocks crossing x=9.0 (simulating a solid tree trunk wall hit during sliding)
        provider.line_of_sight = lambda a, b, **_kw: not (a[0] <= 9.0 <= b[0] or b[0] <= 9.0 <= a[0])
        solver = MotionSolver(provider)
        pts = [{'x': 1.0, 'y': 0.0, 'z': 148.57}, {'x': 2.0, 'y': 0.0, 'z': 147.14}]
        with self.assertRaisesRegex(ValueError, 'slide blocked by VMap obstacle'):
            solver.solve_path([0.0, 0.0, 150.0], pts, enable_gravity=True, run_speed=7.0)

        # With clear LoS, the exact same steep downhill slide succeeds and lands on flat ground below x=12.
        provider.line_of_sight = lambda a, b, **_kw: True
        solved = solver.solve_path([0.0, 0.0, 150.0], pts, enable_gravity=True, run_speed=7.0)
        self.assertGreaterEqual(solved.points[-1]['x'], 12.0)

        # Real-data regression for Ashenvale r3_s2 Move 102 (Kalidartree01.m2 wall at Y=-2221)
        data_root = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data')
        maps_dir = data_root / 'maps'
        vmaps_dir = data_root / 'vmaps'
        vmap_bin = Path(__file__).resolve().parents[1] / '.cache' / 'vmap_query'
        if maps_dir.is_dir() and vmaps_dir.is_dir() and vmap_bin.is_file():
            real_provider = SurfaceProvider(map_id=1, maps_dir=maps_dir, vmaps_dir=vmaps_dir)
            try:
                real_solver = MotionSolver(real_provider)
                # Move 102 approach steps from hillside [2113.72, -2209.16, 149.77] down toward [2105.59, -2218.08, 144.94]
                r3_pts = [
                    {'x': 2107.20, 'y': -2213.22, 'z': 151.61},
                    {'x': 2106.03, 'y': -2214.53, 'z': 150.29},
                    {'x': 2105.16, 'y': -2215.89, 'z': 147.99},
                ]
                with self.assertRaisesRegex(ValueError, 'slide blocked by VMap obstacle'):
                    real_solver.solve_path([2108.53, -2211.73, 152.24], r3_pts, enable_gravity=True, run_speed=7.0)
            finally:
                if real_provider.vmap is not None:
                    real_provider.vmap.close()


if __name__ == '__main__':
    unittest.main()
