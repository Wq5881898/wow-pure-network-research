import copy
import unittest
from types import SimpleNamespace

from agent_wow_region_patrol import Patrol, action, order_nodes, validate_manifest


def manifest():
    a, b, home = [0, 0, 0], [14, 0, 0], [100, 0, 0]
    return {'anchor': home, 'nodes': {
        'a': {'position': a, 'reviewed': True, 'escape': [a, home]},
        'b': {'position': b, 'reviewed': True, 'escape': [b, home]}},
        'legs': {'a>b': {'status': 'PASS', 'risk_reviewed': True, 'path': [a, b]},
                 'b>a': {'status': 'PASS', 'risk_reviewed': True, 'path': [b, a]}}}


def state(combat=False, count=0):
    objects = [{'guid': str(20+i), 'entry': 3248, 'level': 15, 'health': 328,
                'type_id': 3} for i in range(count)]
    return {'self': {'health': 394, 'max_health': 394, 'level': 17,
                     'in_combat': combat, 'ghost': False},
            'transport_poll': {'caught_up': True}, 'visible_objects': objects,
            'event_log': [{'kind': 'attack_start', 'attack': {
                'attacker_guid': obj['guid'], 'target_guid': '9'}} for obj in objects]}


def route(here):
    return {'origin': here, 'points': [{'x': 100, 'y': 0, 'z': 0}],
            'direct_shape_verified': True}


def gate(_=None):
    return {'ready': True, 'contact': {'target_guid': '20', 'fresh': True,
                                     'distance': 3, 'monotonic_ms': 1000}}


class Tests(unittest.TestCase):
    def test_seed_and_s_z(self):
        rows = [['a', 'b'], ['c', 'd']]
        self.assertEqual(order_nodes(rows, 'random', 41), order_nodes(rows, 'random', 41))
        self.assertEqual(order_nodes(rows, 'S', 0), ['a', 'b', 'd', 'c'])
        self.assertEqual(order_nodes(rows, 'Z', 0), ['a', 'b', 'c', 'd'])

    def test_missing_reverse_or_escape(self):
        m = manifest(); del m['legs']['b>a']
        with self.assertRaises(ValueError): validate_manifest(m, ['a', 'b'])
        m = manifest(); m['nodes']['b']['escape'] = [[14, 0, 0], [90, 0, 0]]
        with self.assertRaises(ValueError): validate_manifest(m, ['a', 'b'])

    def test_selected_actual_contact(self):
        self.assertEqual(action(state(True, 1), [0, 0, 0], route([0, 0, 0]),
                                gate(), 1100, {3248}, set())[0], 'fight')

    def test_extra_unknown_low_and_forbidden(self):
        for s in [state(True, 2), state(True, 0)]:
            self.assertEqual(action(s, [0, 0, 0], route([0, 0, 0]), gate(),
                                    1100, {3248}, set())[0], 'recover')
        for key, value in [('health', 100), ('in_combat', None)]:
            s = state(); s['self'][key] = value
            self.assertEqual(action(s, [0, 0, 0], route([0, 0, 0]), gate(),
                                    1100, {3248}, set())[0], 'recover')
        s = state(); s['transport_poll']['caught_up'] = False
        self.assertEqual(action(s, [0, 0, 0], route([0, 0, 0]), gate(),
                                1100, {3248}, set())[0], 'recover')
        self.assertEqual(action(state(True, 1), [0, 0, 0], route([0, 0, 0]),
                                gate(), 1100, {3248}, {'20'})[0], 'recover')

    def test_origin_mismatch(self):
        self.assertEqual(action(state(True, 1), [1, 0, 0], route([0, 0, 0]),
                                gate(), 1100, {3248}, set())[0], 'recover')

    def backend(self, states, fail=False):
        b = SimpleNamespace(submitted_position=[0, 0, 0], cursor=0, stream_now=lambda: 1100)
        current = [0]
        def drain():
            b.cursor += 1
            s = states[min(current[0], len(states)-1)]
            current[0] += 1
            return copy.deepcopy(s)
        def send(points, **_):
            if not fail: b.submitted_position = [points[-1][k] for k in ('x', 'y', 'z')]
            return [], 'ordinary stale candidate' if fail else None
        b.drain, b._send_path = drain, send
        return b

    def test_mid_leg_single_attacker_enters_same_fight(self):
        patrol = Patrol(manifest(), [['a', 'b']], 'S', 3, {3248})
        b = self.backend([state(), state(True, 1), state(True, 1)])
        fought, recovered = [], []
        def fight(*args):
            fought.append(args)
            b.drain = lambda: state()
        result = patrol.move_leg(b, 'a', 'b', route, gate, lambda *_: [],
                                 fight, lambda *a: recovered.append(a), lambda: None)
        self.assertEqual(result, 'arrived'); self.assertEqual(len(fought), 1)
        self.assertFalse(recovered)
        self.assertEqual(fought[0][1]['origin'], [7, 0, 0])

    def test_ordinary_failure_is_next_point_not_logout(self):
        patrol = Patrol(manifest(), [['a', 'b']], 'Z', 5, {3248})
        b = self.backend([state()], fail=True)
        self.assertEqual(patrol.move_leg(b, 'a', 'b', route, gate, lambda *_: [],
                                        lambda *_: self.fail(), lambda *_: self.fail(), lambda: None),
                         'next_point')

    def test_extra_attacker_never_sends_next_move(self):
        patrol = Patrol(manifest(), [['a', 'b']], 'random', 0, {3248})
        b = self.backend([state(True, 2)]); b._send_path = lambda *_a, **_k: self.fail()
        recovered = []
        self.assertEqual(patrol.move_leg(b, 'a', 'b', route, gate, lambda *_: [],
                                        lambda *_: self.fail(), lambda *a: recovered.append(a), lambda: None),
                         'recovered')
        self.assertEqual(len(recovered), 1)


if __name__ == '__main__':
    unittest.main()
