import struct
import unittest
import base64
from agent_wow_worldstate import IncrementalWorld
from train_warrior_once import trainer_list


class TrainerProtocolTests(unittest.TestCase):
    def test_production_world_keeps_new_training_packets_without_decode_failure(self):
        world = IncrementalWorld('offline', '9')
        packets = [{'sequence': i+1, 'monotonic_ms': i, 'opcode': opcode,
                    'payload_base64': base64.b64encode(b'\0').decode()}
                   for i, opcode in enumerate((0x12a,0x12b,0x1b1,0x1b3,0x1b4))]
        state = world.apply(packets)
        self.assertEqual(state['errors'], [])
        self.assertEqual(len(state['event_log']), 5)
    def test_wire_fields_and_multiple_rows(self):
        row = struct.pack('<IBIIIBIIIII', 3127, 0, 95, 0, 0, 6, 0, 0, 0, 0, 0)
        known = struct.pack('<IBIIIBIIIII', 6673, 2, 9, 0, 0, 1, 0, 0, 0, 0, 0)
        result = trainer_list(struct.pack('<QII', 123456789, 0, 2) + row + known + b'Hello\0')
        self.assertEqual(result['guid'], '123456789')
        self.assertEqual(result['spells'][0]['cost'], 95)
        self.assertEqual(result['spells'][0]['required_level'], 6)
        self.assertEqual(result['spells'][1]['usable'], 2)

    def test_truncated_row_refused(self):
        with self.assertRaises(ValueError):
            trainer_list(struct.pack('<QII', 1, 0, 1) + b'\0')
