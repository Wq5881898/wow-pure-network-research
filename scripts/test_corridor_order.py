"""Corridor walking must consume the path in order, never jump between branches."""
import math
import unittest
from unittest.mock import Mock
from agent_wow_travel import travel


class CorridorOrderTests(unittest.TestCase):
    def backend(self, corridor):
        from agent_wow_session import PureNetworkBackend
        b = Mock()
        b._densify = PureNetworkBackend._densify
        b.submitted_position = list(corridor[0])
        b.current_position = list(corridor[0])
        b.observed_position = list(corridor[0])
        b.travel_return_route = {'points': []}
        b.activity = None
        def send(points, run=False, contact_stop=False):
            b.submitted_position = [points[-1]['x'], points[-1]['y'], points[-1]['z']]
            return [{}], None
        b._send_path = Mock(side_effect=send)
        b.drain = Mock(return_value={'self': {'health': 200, 'ghost': False,
                                              'in_combat': False}})
        return b

    def test_self_approaching_path_is_followed_in_order(self):
        # The path returns near its own start; a nearest-point lookup would jump.
        corridor = [[0, 0, 0], [10, 0, 0], [20, 0, 0], [12, 0, 0], [4, 0, 0],
                    [6, 0, 0], [16, 0, 0]]
        b = self.backend(corridor)
        report = {}
        import agent_wow_travel
        original = agent_wow_travel.prepare_return
        agent_wow_travel.prepare_return = (lambda backend, accumulated, planned:
                                            ([list(p) for p in accumulated]
                                             + [dict(p) for p in planned],
                                             list(reversed(accumulated))))
        try:
            travel(b, report=report, goal=[16, 0, 0], legs=10, radius=12, stop_distance=1,
                   validated_corridor=corridor)
        finally:
            agent_wow_travel.prepare_return = original
        moves = [call.args[0] for call in b._send_path.call_args_list]
        self.assertTrue(moves)
        for index, path in enumerate(moves):
            previous = [0, 0, 0] if index == 0 else [moves[index-1][-1]['x'],
                                                         moves[index-1][-1]['y'],
                                                         moves[index-1][-1]['z']]
            for point in path[1:]:
                self.assertLessEqual(math.dist(previous, [point['x'], point['y'], point['z']]), 15)
                previous = [point['x'], point['y'], point['z']]

    def test_far_off_corridor_start_replans_instead_of_refusing(self):
        corridor = [[100, 0, 0], [110, 0, 0]]
        b = self.backend(corridor)
        b.submitted_position = [0, 0, 0]
        b._nav = Mock(return_value={'waypoints': [[0, 0, 0], [5, 0, 0], [10, 0, 0]],
                                    'surface_samples': [[0, 0, 0], [5, 0, 0], [10, 0, 0]]})
        report = {}
        import agent_wow_travel
        original = agent_wow_travel.prepare_return
        agent_wow_travel.prepare_return = (lambda backend, accumulated, planned:
                                            ([list(p) for p in accumulated]
                                             + [dict(p) for p in planned],
                                             list(reversed(accumulated))))
        try:
            travel(b, report=report, goal=[10, 0, 0], legs=3, radius=12, stop_distance=1,
                   validated_corridor=corridor)
        finally:
            agent_wow_travel.prepare_return = original
        self.assertTrue(b._nav.called)


if __name__ == '__main__':
    unittest.main()
