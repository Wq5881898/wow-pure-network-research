import base64
import os
from pathlib import Path
from dataclasses import replace
import struct
import unittest
from unittest.mock import Mock

from warrior_hamstring import Hamstring, HamstringEvidence


def packed(guid):
    values = [(guid >> (8*i)) & 255 for i in range(8)]
    return bytes([sum(1 << i for i, v in enumerate(values) if v)]) + bytes(v for v in values if v)


class HamstringTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.backend = Mock(self_guid='9')
        self.control = Hamstring(self.backend, clock=lambda: self.now)
        self.evidence = HamstringEvidence('1234', frozenset({1715}), 17, 5, 10, True, True)
        self.state = {'self': {'health': 308, 'ghost': False, 'in_combat': True, 'powers': [0, 100]},
                      'visible_objects': [{'guid': '1234', 'type_id': 3, 'health': 100}],
                      'event_log': [{'sequence': 1, 'kind': 'attack_start',
                                     'attack': {'attacker_guid': '1234', 'target_guid': '9'}}]}

    def aura(self, guid=1234, spell=1715, duration=15000, caster=9, flags=0x20, seq=2):
        raw = packed(guid) + struct.pack('<BIBBB', 2, spell, flags, 13, 1)
        if not flags & 8:
            raw += packed(caster)
        if flags & 0x20:
            raw += struct.pack('<II', 15000, duration)
        return {'sequence': seq, 'opcode': 0x495, 'payload_base64': base64.b64encode(raw).decode()}

    def test_gate_matrix(self):
        for changes in ({'learned_spells': frozenset()}, {'spellbook_verified': False},
                        {'stance_form': 18}, {'stance_form': 0}, {'distance_yards': 5.01},
                        {'distance_yards': float('nan')}, {'range_verified': False},
                        {'observed_at': 8}, {'observed_at': 11}, {'target_guid': '9'},
                        {'target_guid': '0'}, {'target_guid': '-1'}, {'target_guid': '01234'},
                        {'target_guid': str(2**64)}, {'target_guid': '5678'}):
            with self.subTest(changes=changes):
                self.assertFalse(self.control.dispatch(self.state, replace(self.evidence, **changes))['dispatched'])
        self.backend.rpc.assert_not_called()

    def test_player_gates(self):
        for field, value in [('health', 0), ('ghost', True), ('ghost', None),
                             ('in_combat', False), ('powers', [0, 99]), ('powers', []),
                             ('health', float('nan')), ('powers', [0, float('nan')])]:
            with self.subTest(field=field, value=value):
                state = {**self.state, 'self': {**self.state['self'], field: value}}
                self.assertFalse(self.control.dispatch(state, self.evidence)['dispatched'])
        self.backend.rpc.assert_not_called()

    def test_second_invisible_attacker_and_wrong_attack_direction(self):
        self.state['event_log'].append({'sequence': 2, 'kind': 'attacker_state',
                                       'attack': {'attacker_guid': '5678', 'target_guid': '9'}})
        self.assertFalse(self.control.dispatch(self.state, self.evidence)['dispatched'])
        self.state['event_log'] = [{'sequence': 3, 'kind': 'attack_start',
                                   'attack': {'attacker_guid': '9', 'target_guid': '1234'}}]
        self.assertFalse(self.control.dispatch(self.state, self.evidence)['dispatched'])
        self.backend.rpc.assert_not_called()

    def test_dispatch_once_and_rpc_not_confirmation(self):
        self.assertFalse(self.control.dispatch(self.state, self.evidence)['confirmed'])
        self.assertFalse(self.control.confirm(self.state)['confirmed'])
        self.control.dispatch(self.state, self.evidence)
        self.backend.rpc.assert_called_once_with('bridge.hamstring', {'guid': '1234', 'castCount': 1})

    def test_transport_exception_is_latched(self):
        self.backend.rpc.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.control.dispatch(self.state, self.evidence)
        self.control.dispatch(self.state, self.evidence)
        self.backend.rpc.assert_called_once()

    def test_only_correct_new_aura_with_duration_confirms(self):
        self.control.dispatch(self.state, self.evidence)
        for kwargs in ({'guid': 5678}, {'spell': 6673}, {'caster': 8},
                       {'flags': 0x28}, {'flags': 0}, {'duration': 0},
                       {'duration': 16000}, {'seq': 1}):
            with self.subTest(kwargs=kwargs):
                # Independent observations preserve the dispatch baseline.
                self.control.baseline = 1
                result = self.control.confirm({'event_log': [self.aura(**kwargs)]})
                self.assertFalse(result['confirmed'])
        self.control.baseline = 1
        self.state['event_log'].append(self.aura())
        self.now = 11
        self.assertEqual(self.control.confirm(self.state)['remaining_ms'], 14000)
        self.now = 12
        self.assertEqual(self.control.confirm(self.state)['remaining_ms'], 13000)
        self.now = 26
        self.assertFalse(self.control.confirm(self.state)['confirmed'])

    def test_remove_and_empty_full_update_clear_confirmation(self):
        self.control.dispatch(self.state, self.evidence)
        self.assertTrue(self.control.confirm({'event_log': [self.aura()]})['confirmed'])
        remove = packed(1234) + struct.pack('<BI', 2, 0)
        self.assertFalse(self.control.confirm({'event_log': [{'sequence': 3, 'opcode': 0x495,
                         'payload_base64': base64.b64encode(remove).decode()}]})['confirmed'])
        self.assertTrue(self.control.confirm({'event_log': [self.aura(seq=4)]})['confirmed'])
        self.assertFalse(self.control.confirm({'event_log': [{'sequence': 5, 'opcode': 0x496,
                         'payload_base64': base64.b64encode(packed(1234)).decode()}]})['confirmed'])

    def test_malformed_aura_does_not_confirm(self):
        self.control.dispatch(self.state, self.evidence)
        self.assertFalse(self.control.confirm({'event_log': [{'sequence': 2, 'opcode': 0x495,
                         'payload_base64': 'AQ=='}]})['confirmed'])

    def test_local_dbc_contract_when_available(self):
        path = Path(os.environ.get('HAMSTRING_SPELL_DBC',
                    r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\data\dbc\Spell.dbc'))
        if not path.is_file():
            self.skipTest('local Spell.dbc unavailable')
        raw = path.read_bytes()
        magic, count, fields, size, strings = struct.unpack_from('<4s4I', raw)
        self.assertEqual(magic, b'WDBC')
        self.assertEqual(len(raw), 20 + count * size + strings)
        row = next(struct.unpack_from('<' + 'I'*fields, raw, 20+i*size)
                   for i in range(count) if struct.unpack_from('<I', raw, 20+i*size)[0] == 1715)
        # Column indices from this core's DBCStructure.h SpellEntry.
        self.assertEqual(row[12], (1 << (17-1)) | (1 << (19-1)))
        self.assertEqual(row[14], 0)
        self.assertEqual((row[41], row[42]), (1, 100))


if __name__ == '__main__':
    unittest.main()
