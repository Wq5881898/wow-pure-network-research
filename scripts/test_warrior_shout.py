import struct
import unittest
from unittest.mock import Mock
from warrior_shout import aura_records, BattleShout


class ShoutTests(unittest.TestCase):
    def test_self_aura_duration_and_no_caster_field(self):
        data = b'\x01\x09' + struct.pack('<BIBBBII', 2, 6673, 0x28, 9, 1, 120000, 110000)
        self.assertEqual(aura_records(data)[0]['duration'], 110000)

    def test_rage_gate_and_retry_backoff(self):
        backend = Mock(self_guid='9')
        shout = BattleShout(backend)
        state = {'self':{'health':222,'ghost':False,'powers':[0,99]},'event_log':[]}
        shout.tick(state)
        backend.rpc.assert_not_called()
        state['self']['powers'][1] = 100
        shout.tick(state)
        shout.tick(state)
        backend.rpc.assert_called_once()
