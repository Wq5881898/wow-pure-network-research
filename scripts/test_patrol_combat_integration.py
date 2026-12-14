import unittest
from unittest.mock import patch

from agent_wow_patrol_combat import PatrolCombat
from agent_wow_region_patrol import Patrol
from test_region_patrol import manifest, state, route, gate


class Backend:
    def __init__(self):
        self.submitted_position = [0, 0, 0]
        self.cursor, self.moves = 0, 0
        self.state = state()
        self.events = []
    def stream_now(self): return 1100
    def drain(self):
        self.cursor += 1
        return self.state
    def observe(self): return self.state
    def rpc(self, name, args):
        self.events.append(name)
        return {'result': {}}
    def _send_path(self, points, **kwargs):
        self.moves += 1
        landing = [points[-1][k] for k in ('x', 'y', 'z')]
        self.submitted_position = landing
        self.events.append(('accepted', landing))
        if self.moves == 2:
            self.state = state(True, 1)
            self.state['visible_objects'][0]['level'] = 16
        return [{'result': {'submittedPosition': landing}}], None


class Tests(unittest.TestCase):
    def controller(self, b):
        def rest():
            b.events.append('rest'); b.state = state()
        def retreat(backend, observed, path):
            self.assertEqual(path['origin'], backend.submitted_position)
            b.events.append('recovery'); b.state = state()
            return {'combat_cleared': True}
        return PatrolCombat(b, retreat, rest, lambda *a: b.events.append(a[0]),
                            {1715}, lambda _: {'form': 17}, lambda *_: {}, lambda *_: True)

    def test_second_rpc_single16_kill_rest_next_node(self):
        m = manifest()
        m['nodes']['c'] = {'position': [28, 0, 0], 'reviewed': True,
                           'escape': [[28, 0, 0], [100, 0, 0]]}
        for a, z in [('b', 'c'), ('c', 'b')]:
            m['legs'][a+'>'+z] = {'status': 'PASS', 'risk_reviewed': True,
                                  'path': [m['nodes'][a]['position'], m['nodes'][z]['position']]}
        b = Backend(); controller = self.controller(b)
        patrol = Patrol(m, [['a', 'b', 'c']], 'Z', 9, {3248, 4127, 3425})
        def same_fight(*args, **kwargs):
            self.assertTrue(b.state['self']['in_combat'])
            self.assertEqual(args[2], '20')
            self.assertEqual(b.moves, 2)
            b.state = state(); b.events.append('kill')
            return ({'outcome': 'target_dead'}, b.state)
        with patch('agent_wow_patrol_combat.fight', same_fight):
            for a, z in [('a', 'b'), ('b', 'c')]:
                self.assertEqual(patrol.move_leg(b, a, z, route, gate, lambda *_: [],
                                                controller.fight, controller.recover, controller.rest), 'arrived')
        self.assertIn('kill', b.events)
        self.assertNotIn('recovery', b.events)
        self.assertEqual(b.submitted_position, [28, 0, 0])

    def test_multi_recovery_then_next_reviewed_leg(self):
        b = Backend(); b.state = state(True, 2); controller = self.controller(b)
        patrol = Patrol(manifest(), [['a', 'b']], 'Z', 2, {3248})
        self.assertEqual(patrol.move_leg(b, 'a', 'b', route, gate, lambda *_: [],
                                        controller.fight, controller.recover, controller.rest), 'recovered')
        self.assertEqual(b.moves, 0)
        b.moves = 3  # replay remains at verified a; no synthetic reconnect
        self.assertEqual(patrol.move_leg(b, 'a', 'b', route, gate, lambda *_: [],
                                        controller.fight, controller.recover, controller.rest), 'arrived')
        self.assertIn('recovery', b.events)


if __name__ == '__main__': unittest.main()
