import json
from pathlib import Path
from tempfile import TemporaryDirectory
import types
import unittest
from unittest.mock import patch

from leveling_rectangle import prepare, record_coverage
from plan_rectangle_area import bounds_for, measure_coverage, plan
from agent_wow_target_loop import active_objective_counts, choose_from_scan, patrol_objective_scores


class AreaPlanTests(unittest.TestCase):
    def test_two_covered_spawns_cannot_hide_missing_second_species(self):
        spec = {'database_targets': True, 'cycle_patrol': True, 'required_covered_entries': [21, 22],
                'area_inventory': {'spawns': [
                    {'spawn': 1, 'entry': 21, 'position': [1, 0, 0]},
                    {'spawn': 2, 'entry': 21, 'position': [2, 0, 0]},
                    {'spawn': 3, 'entry': 22, 'position': [2, 31, 0]},
                ]}}
        with self.assertRaisesRegex(ValueError, r'entries: \[22\]'):
            record_coverage(spec, [[[0, 0, 0], [10, 0, 0]]])

    def test_coordinates_only_derive_bounds_with_margin(self):
        self.assertEqual(bounds_for({'patrol': [[30, -20, 3], [40, 5, 4]], 'bounds_margin': 10}),
                         [20, 50, -30, 15])

    def test_coverage_uses_surface_segment_and_height(self):
        rows = measure_coverage([[[0,0,0], [100,0,0]]], [
            {'spawn': 1, 'entry': 21, 'position': [50,0,0]},
            {'spawn': 2, 'entry': 21, 'position': [50,0,31]},
        ])
        self.assertEqual([(r['distance'], r['within_scan_range']) for r in rows], [(0, True), (31, False)])

    def test_groups_acceptance_and_distinguishes_kills_from_drops(self):
        spawn = {'entry': 21, 'position': [9, 0, 0]}
        stop = {'entry': 31, 'position': [0, 0, 0]}
        queries = iter([
            [spawn], [{'entry': 21, 'item': 41}],
            [{'quest': 1, 'npc_go': [21, 3, 21, 1], 'items': []},
             {'quest': 2, 'npc_go': [], 'items': [41, 2]}],
            [dict(stop, quest=1), dict(stop, quest=2)], [dict(stop, quest=2)],
        ])
        result = plan({'bounds': [-1, 11, -1, 10], 'patrol': [[0, 0, 0], [10, 0, 0]]},
                      1, 18, query=lambda _: next(queries), factions=[189])
        self.assertEqual(result['quest_stops'][0]['quests'], [1, 2])
        self.assertEqual(result['quest_stops'][1]['kind'], 'turn_in')
        self.assertEqual(result['shared_objectives'], {21: [1]})
        self.assertEqual(result['shared_drops'], {21: [2]})
        self.assertEqual(spawn['nearest_patrol_point'], 1)
        counts = active_objective_counts(result, [{'quest': 1, 'state': 0}])
        rows = [(1, {'guid': 'near', 'entry': 22, 'level': 18}, [1, 0, 0], ''),
                (20, {'guid': 'quest', 'entry': 21, 'level': 18}, [20, 0, 0], '')]
        self.assertEqual(choose_from_scan(rows, 18, active_objectives=counts)[1]['guid'], 'quest')
        self.assertEqual(choose_from_scan(rows, 18)[1]['guid'], 'near')
        result['surface_coverage'] = [
            {'closest_leg': 2, 'entry': 21, 'within_scan_range': True},
            {'closest_leg': 3, 'entry': 21, 'within_scan_range': False},
        ]
        self.assertEqual(patrol_objective_scores(result, counts), {'2': 1})

    def test_prepare_closes_ordered_patrol_and_rejects_blocked_leg(self):
        spec = dict(bounds=[0, 30, 0, 30], patrol=[[20, 10, 0], [20, 20, 0]],
                    login_anchor=[-60, 10, 0], goal=[10, 10, 0], refuge=[-60, 10, 0],
                    cycle_patrol=True)
        with TemporaryDirectory() as tmp, patch('agent_wow_surface_plan.path', lambda a, b, **_: [a, b]), patch('agent_wow_surface_plan.blockers', lambda leg, **_: []):
            output = Path(tmp)/'surface.json'
            prepare(dict(spec), output)
            legs = json.loads(output.read_text())['legs']
            self.assertEqual([leg[-1] for leg in legs], [*spec['patrol'], spec['goal']])
            with patch('agent_wow_surface_plan.blockers', lambda leg, **_: leg[-1] == spec['patrol'][1]):
                with self.assertRaisesRegex(ValueError, 'patrol leg'):
                    prepare(dict(spec), Path(tmp)/'blocked.json')
