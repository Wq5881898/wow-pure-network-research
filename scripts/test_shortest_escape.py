"""Among verified anchors the shorter escape route wins; fan is the fallback."""
import math
import unittest
from unittest.mock import Mock, patch
from agent_wow_session import PureNetworkBackend


class ShortestEscapeTests(unittest.TestCase):
    def backend(self, anchors):
        b = PureNetworkBackend('offline_escape')
        b.self_guid = '9'
        b.submitted_position = [0, 0, 0]
        b.target = {'guid': '42', 'movement': {'position_xyzo': [10, 0, 0]}}
        b.escape_safe_anchors = anchors
        def nav(start, destination):
            return {'waypoints': [[start[0], start[1], start[2]],
                                   [destination[0], destination[1], destination[2]]],
                    'surface_samples': [[start[0], start[1], start[2]],
                                        [destination[0], destination[1], destination[2]]]}
        b._nav = Mock(side_effect=nav)
        return b

    def test_nearest_verified_anchor_wins_over_a_distant_one(self):
        b = self.backend([[900, 0, 0], [200, 0, 5]])
        with patch('agent_wow_session.estimated_position', return_value=([10, 0, 0], None)):
            route = b.plan_escape_route(min_distance=20, candidates=4)
        self.assertEqual(route.get('safe_anchor'), [200, 0, 5])
        self.assertLess(route['route_length_yards'], 400)

    def test_fan_route_is_used_when_no_anchor_qualifies(self):
        b = self.backend([[2, 0, 0]])  # too close to the hostile's spawn
        with patch('agent_wow_session.estimated_position', return_value=([10, 0, 0], None)):
            route = b.plan_escape_route(min_distance=165, candidates=6)
        self.assertIsNotNone(route)
        self.assertIsNone(route.get('safe_anchor'))
        self.assertIn('considered_routes', route)


if __name__ == '__main__':
    unittest.main()
