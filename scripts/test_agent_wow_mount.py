import base64
import struct
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_mount import (
    dismount_if_mounted,
    extract_known_spells_from_state,
    mount_for_corridor,
    select_mount_spell,
)
from agent_wow_worldstate import replay, summarize


class _FakeBackend:
    def __init__(self, states):
        self.states = list(states)
        self.idx = 0
        self.rpcs = []

    def drain(self):
        st = self.states[min(self.idx, len(self.states) - 1)]
        if self.idx < len(self.states) - 1:
            self.idx += 1
        return st

    def rpc(self, method, params):
        self.rpcs.append((method, params))
        return {'result': {}}


class TestAgentWowMount(unittest.TestCase):
    def test_select_mount_spell_prefers_epic_over_normal(self):
        self.assertEqual(select_mount_spell({6654, 23252}), 23252)
        self.assertEqual(select_mount_spell({6654}), 6654)
        self.assertIsNone(select_mount_spell({78, 772}))
        self.assertEqual(select_mount_spell({6654, 23252}, configured_spell_id=6654), 6654)

    def test_extract_known_spells_from_initial_and_learned(self):
        init_payload = struct.pack('<BH', 0, 2) + struct.pack('<IH', 6654, 0) + struct.pack('<IH', 23252, 0)
        learned_payload = struct.pack('<I', 23250)
        state = {
            'event_log': [
                {'kind': 'training_raw', 'opcode': 0x12a, 'payload_base64': base64.b64encode(init_payload).decode()},
                {'kind': 'training_raw', 'opcode': 0x12b, 'payload_base64': base64.b64encode(learned_payload).decode()},
            ]
        }
        self.assertEqual(extract_known_spells_from_state(state), {6654, 23252, 23250})

    def test_mount_for_corridor_success_and_skips(self):
        base_self = {'guid': '9', 'health': 3000, 'max_health': 3000, 'ghost': False, 'in_combat': False, 'mounted': False, 'mount_display_id': 0}
        mounted_self = dict(base_self, mounted=True, mount_display_id=14334)
        now = [0.0]
        def clk():
            now[0] += 0.2
            return now[0]

        b = _FakeBackend([
            {'self': base_self, 'visible_objects': []},
            {'self': base_self, 'visible_objects': []},
            {'self': mounted_self, 'visible_objects': []},
        ])
        res = mount_for_corridor(b, self_guid='9', known_spells={6654, 23252}, path_distance=840.0, sleep_fn=lambda _: None, clock_fn=clk)
        self.assertEqual(res['status'], 'mounted')
        self.assertEqual(res['spell_id'], 23252)
        self.assertEqual(b.rpcs, [('bridge.cast_warrior_spell', {'spell': 23252, 'targetGuid': '0', 'castCount': 1})])

        # Skips short path
        b2 = _FakeBackend([{'self': base_self, 'visible_objects': []}])
        res2 = mount_for_corridor(b2, self_guid='9', known_spells={23252}, path_distance=20.0, min_distance=60.0)
        self.assertEqual(res2['status'], 'skipped_short_path')
        self.assertEqual(b2.rpcs, [])

        # Skips in combat
        combat_self = dict(base_self, in_combat=True)
        b3 = _FakeBackend([{'self': combat_self, 'visible_objects': []}])
        res3 = mount_for_corridor(b3, self_guid='9', known_spells={23252}, path_distance=500.0)
        self.assertEqual(res3['status'], 'skipped_in_combat')
        self.assertEqual(b3.rpcs, [])

    def test_dismount_if_mounted(self):
        mounted_self = {'guid': '9', 'mounted': True, 'mount_display_id': 14334}
        unmounted_self = {'guid': '9', 'mounted': False, 'mount_display_id': 0}
        now = [0.0]
        def clk():
            now[0] += 0.1
            return now[0]
        b = _FakeBackend([{'self': mounted_self}, {'self': unmounted_self}])
        res = dismount_if_mounted(b, sleep_fn=lambda _: None, clock_fn=clk)
        self.assertEqual(res['status'], 'dismounted')
        self.assertEqual(b.rpcs, [('bridge.dismount', {})])

    def test_worldstate_mount_fields_and_0xe2(self):
        s = summarize({'guid': '9', 'type_id': 4, 'fields': {'69': 14334, '24': 3000, '32': 3000}})
        self.assertEqual(s['mount_display_id'], 14334)
        self.assertTrue(s['mounted'])

        payload = b'\x01\x09' + struct.pack('<IBf', 1, 0, 14.0)
        rep = replay({
            'session_id': 's1',
            'self_guid': '9',
            'capture_complete': True,
            'packets': [{'sequence': 1, 'monotonic_ms': 10, 'opcode': 0x0e2, 'payload_base64': base64.b64encode(payload).decode()}],
        })
        self.assertEqual(rep['status'], 'PASS')
        self.assertEqual(rep['event_log'][0]['kind'], 'force_run_speed_change')


if __name__ == '__main__':
    unittest.main()
