"""Offline unit tests for scripts/use_hearthstone_once.py (zero live sessions, zero DB calls)."""
import base64
import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from use_hearthstone_once import (
    HEARTHSTONE_ITEM_ENTRY,
    HEARTHSTONE_SPELL_ID,
    OP_BINDPOINTUPDATE,
    OP_CAST_FAILED,
    OP_INVENTORY_CHANGE_FAILURE,
    OP_NEW_WORLD,
    OP_SPELL_GO,
    OP_SPELL_START,
    OP_TELEPORT_ACK,
    OP_TRANSFER_ABORTED,
    OP_TRANSFER_PENDING,
    decode_bindpoint_update,
    decode_player_bound,
    execute_hearthstone,
    extract_latest_homebind_from_state,
    find_hearthstone_slot,
    inspect_hearthstone_events,
    parse_expected_homebind_arg,
    verify_landing_matches_homebind,
)


def _pack_guid(guid: int) -> bytes:
    mask = 0
    raw = bytearray()
    for i in range(8):
        b = (guid >> (8 * i)) & 0xFF
        if b:
            mask |= 1 << i
            raw.append(b)
    return bytes([mask]) + bytes(raw)


def _spell_start_b64(caster: int, spell: int, cast_ms: int = 10000, cast_count: int = 1) -> str:
    pg = _pack_guid(caster)
    payload = pg + pg + struct.pack('<BIII', cast_count, spell, 0, cast_ms)
    return base64.b64encode(payload).decode()


def _spell_go_b64(caster: int, spell: int, cast_count: int = 1) -> str:
    pg = _pack_guid(caster)
    payload = pg + pg + struct.pack('<BIIIBB', cast_count, spell, 0, 1000, 0, 0)
    return base64.b64encode(payload).decode()


def _cast_failed_b64(spell: int, reason: int = 52, cast_count: int = 1) -> str:
    payload = struct.pack('<BIB', cast_count, spell, reason)
    return base64.b64encode(payload).decode()


def _bindpoint_b64(x: float, y: float, z: float, map_id: int, area_id: int) -> str:
    return base64.b64encode(struct.pack('<fffII', x, y, z, map_id, area_id)).decode()


def _make_base_state(self_guid='14', *, has_hearthstone=True, mounted=False, in_combat=False,
                     start_map=1, start_pos=(100.0, -2500.0, 90.0), homebind=None, extra_events=()):
    hs_guid = 900001
    # Backpack slot 23 stored at PLAYER_FIELD_PACK_SLOT_1 = 370 (lo=370, hi=371)
    player_fields = {}
    visible = [
        {'guid': str(self_guid), 'type_id': 4, 'movement': {'position_xyzo': [*start_pos, 0.0]}},
    ]
    if has_hearthstone:
        player_fields['370'] = hs_guid & 0xFFFFFFFF
        player_fields['371'] = (hs_guid >> 32) & 0xFFFFFFFF
        visible.append({
            'guid': str(hs_guid),
            'entry': HEARTHSTONE_ITEM_ENTRY,
            'owner_guid': str(self_guid),
        })
    event_log = [
        {'sequence': 1, 'kind': 3, 'guid': str(self_guid), 'fields': player_fields},
    ]
    if homebind is not None:
        bx, by, bz = homebind['position']
        event_log.append({
            'sequence': 2,
            'kind': 'homebind',
            'opcode': OP_BINDPOINTUPDATE,
            'payload_base64': _bindpoint_b64(bx, by, bz, homebind['map_id'], homebind.get('area_id', 1637)),
        })
    event_log.extend(extra_events)
    return {
        'login': {'map': start_map, 'position_xyzo': [*start_pos, 0.0]},
        'self': {
            'guid': str(self_guid),
            'health': 800,
            'max_health': 800,
            'level': 20,
            'ghost': False,
            'in_combat': in_combat,
            'mounted': mounted,
        },
        'visible_objects': visible,
        'event_log': event_log,
    }


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, dt):
        self.now += dt


class FakeBackend:
    def __init__(self, states, rpc_replies=None, *, start_map=1, start_pos=(100.0, -2500.0, 90.0)):
        self.states = list(states)
        self.idx = 0
        self.rpc_replies = list(rpc_replies or [{}])
        self.rpc_calls = []
        self.cursor = 5
        self.current_map_id = start_map
        self.submitted_position = list(start_pos)
        self.observed_position = list(start_pos)

    def drain(self):
        st = self.states[min(self.idx, len(self.states) - 1)]
        if self.idx < len(self.states) - 1:
            self.idx += 1
        # Simulate PureNetworkBackend syncing map/pos on 0x0C7 / 0x03E
        for ev in st.get('event_log') or ():
            if ev.get('kind') == 'teleport_ack' and ev.get('position_xyzo'):
                self.observed_position = list(ev['position_xyzo'][:3])
                self.submitted_position = list(ev['position_xyzo'][:3])
            elif ev.get('kind') == 'new_world' and ev.get('position_xyzo') is not None:
                self.current_map_id = int(ev['map'])
                self.observed_position = list(ev['position_xyzo'][:3])
                self.submitted_position = list(ev['position_xyzo'][:3])
        return st

    def rpc(self, method, payload):
        self.rpc_calls.append((method, payload))
        if self.rpc_replies:
            return self.rpc_replies.pop(0)
        return {}


class TestUseHearthstoneOnce(unittest.TestCase):
    def test_decode_bindpoint_and_player_bound(self):
        raw = struct.pack('<fffII', 1633.0, -4438.5, 15.8, 1, 1637)
        dec = decode_bindpoint_update(raw)
        self.assertEqual(dec['map_id'], 1)
        self.assertEqual(dec['area_id'], 1637)
        self.assertAlmostEqual(dec['position'][0], 1633.0, places=3)
        self.assertAlmostEqual(dec['position'][1], -4438.5, places=3)
        self.assertAlmostEqual(dec['position'][2], 15.8, places=3)
        with self.assertRaises(ValueError):
            decode_bindpoint_update(b'\x00' * 19)

        pb = decode_player_bound(struct.pack('<QI', 0xF130001B11001235, 1637))
        self.assertEqual(pb['area_id'], 1637)
        self.assertEqual(pb['caster_guid'], str(0xF130001B11001235))

    def test_parse_expected_homebind_arg(self):
        hb = parse_expected_homebind_arg('1, 1633.0, -4438.5, 15.8')
        self.assertEqual(hb['map_id'], 1)
        self.assertEqual(hb['position'], [1633.0, -4438.5, 15.8])
        with self.assertRaises(ValueError):
            parse_expected_homebind_arg('1,2,3')

    def test_same_map_hearthstone_0c7_success_and_homebind_verified(self):
        hb = {'map_id': 1, 'area_id': 1637, 'position': [1633.1, -4438.6, 15.76], 'source': 'character_homebind_db'}
        s0 = _make_base_state('14', homebind=hb)
        s1 = _make_base_state('14', homebind=hb, extra_events=[
            {'sequence': 6, 'opcode': OP_SPELL_START, 'payload_base64': _spell_start_b64(14, HEARTHSTONE_SPELL_ID, 10000)},
        ])
        s2 = _make_base_state('14', homebind=hb, extra_events=[
            {'sequence': 6, 'opcode': OP_SPELL_START, 'payload_base64': _spell_start_b64(14, HEARTHSTONE_SPELL_ID, 10000)},
            {'sequence': 7, 'opcode': OP_SPELL_GO, 'payload_base64': _spell_go_b64(14, HEARTHSTONE_SPELL_ID)},
            {'sequence': 8, 'kind': 'teleport_ack', 'opcode': OP_TELEPORT_ACK, 'guid': '14',
             'position_xyzo': [1633.1, -4438.6, 15.76, 2.75]},
        ])
        backend = FakeBackend([s0, s1, s2, s2])
        clock = FakeClock()
        rep = execute_hearthstone(
            backend, char_guid='14', expected_homebind=hb,
            cast_timeout=16.0, post_teleport_settle=0.5,
            sleep_fn=clock.sleep, clock_fn=clock,
        )
        self.assertEqual(rep['status'], 'hearthstone_verified')
        self.assertEqual(rep['teleport_mode'], 'same_map_teleport_ack')
        self.assertEqual(rep['landed_map'], 1)
        self.assertTrue(rep['homebind_verification']['matched'])
        self.assertEqual(rep['homebind_verification']['distance_yd'], 0.0)
        self.assertEqual(backend.rpc_calls[0][0], 'bridge.use_food')
        self.assertEqual(backend.rpc_calls[0][1]['entry'], HEARTHSTONE_ITEM_ENTRY)
        self.assertEqual(backend.rpc_calls[0][1]['bag'], 255)
        self.assertEqual(backend.rpc_calls[0][1]['slot'], 23)

    def test_cross_map_hearthstone_03e_success(self):
        hb = {'map_id': 1, 'area_id': 1637, 'position': [1633.1, -4438.6, 15.76], 'source': 'character_homebind_db'}
        s0 = _make_base_state('14', start_map=0, start_pos=(-8900.0, -150.0, 82.0), homebind=hb)
        s1 = _make_base_state('14', start_map=0, homebind=hb, extra_events=[
            {'sequence': 6, 'opcode': OP_SPELL_START, 'payload_base64': _spell_start_b64(14, HEARTHSTONE_SPELL_ID, 10000)},
            {'sequence': 7, 'kind': 'transfer_pending', 'opcode': OP_TRANSFER_PENDING, 'map': 1},
        ])
        s2 = _make_base_state('14', start_map=1, homebind=hb, extra_events=[
            {'sequence': 6, 'opcode': OP_SPELL_START, 'payload_base64': _spell_start_b64(14, HEARTHSTONE_SPELL_ID, 10000)},
            {'sequence': 7, 'kind': 'transfer_pending', 'opcode': OP_TRANSFER_PENDING, 'map': 1},
            {'sequence': 8, 'kind': 'new_world', 'opcode': OP_NEW_WORLD, 'map': 1,
             'position_xyzo': [1633.2, -4438.5, 15.8, 2.75]},
        ])
        backend = FakeBackend([s0, s1, s2, s2], start_map=0, start_pos=(-8900.0, -150.0, 82.0))
        clock = FakeClock()
        rep = execute_hearthstone(
            backend, char_guid='14', expected_homebind=hb,
            cast_timeout=16.0, post_teleport_settle=0.5,
            sleep_fn=clock.sleep, clock_fn=clock,
        )
        self.assertEqual(rep['status'], 'hearthstone_verified')
        self.assertEqual(rep['teleport_mode'], 'cross_map_new_world')
        self.assertEqual(rep['landed_map'], 1)
        self.assertTrue(rep['homebind_verification']['matched'])

    def test_auto_dismount_before_hearthstone(self):
        hb = {'map_id': 1, 'position': [340.0, -4686.0, 16.5], 'source': 'SMSG_BINDPOINTUPDATE'}
        s_mounted = _make_base_state('14', mounted=True, homebind=hb)
        s_unmounted = _make_base_state('14', mounted=False, homebind=hb)
        s_landed = _make_base_state('14', mounted=False, homebind=hb, extra_events=[
            {'sequence': 9, 'kind': 'teleport_ack', 'opcode': OP_TELEPORT_ACK, 'guid': '14',
             'position_xyzo': [340.0, -4686.0, 16.5, 0.0]},
        ])
        # drain order: initial(mounted) -> dismount_if_mounted initial(mounted) -> confirm(unmounted)
        # -> post-dismount drain(unmounted) -> poll(landed) -> settle(landed)
        backend = FakeBackend([s_mounted, s_mounted, s_unmounted, s_unmounted, s_landed, s_landed],
                              rpc_replies=[{}, {}])
        clock = FakeClock()
        rep = execute_hearthstone(
            backend, char_guid='14', expected_homebind=None,
            cast_timeout=16.0, post_teleport_settle=0.25,
            sleep_fn=clock.sleep, clock_fn=clock,
        )
        self.assertEqual(rep['status'], 'hearthstone_verified')
        self.assertEqual(backend.rpc_calls[0][0], 'bridge.dismount')
        self.assertEqual(backend.rpc_calls[1][0], 'bridge.use_food')
        # Also verified homebind automatically extracted from login SMSG_BINDPOINTUPDATE!
        self.assertEqual(rep['target_homebind']['source'], 'SMSG_BINDPOINTUPDATE')

    def test_cast_failed_on_cooldown_aborts_immediately(self):
        s0 = _make_base_state('14')
        s1 = _make_base_state('14', extra_events=[
            {'sequence': 6, 'opcode': OP_CAST_FAILED, 'payload_base64': _cast_failed_b64(HEARTHSTONE_SPELL_ID, reason=61)},
        ])
        backend = FakeBackend([s0, s1])
        clock = FakeClock()
        rep = execute_hearthstone(
            backend, char_guid='14', cast_timeout=16.0,
            sleep_fn=clock.sleep, clock_fn=clock,
        )
        self.assertEqual(rep['status'], 'cast_failed')
        self.assertEqual(rep['cast_evidence']['cast_failed']['reason'], 61)

    def test_combat_aborts_before_and_during_cast(self):
        s_combat = _make_base_state('14', in_combat=True)
        backend = FakeBackend([s_combat])
        clock = FakeClock()
        rep = execute_hearthstone(backend, char_guid='14', sleep_fn=clock.sleep, clock_fn=clock)
        self.assertEqual(rep['status'], 'aborted_unsafe_in_combat')
        self.assertEqual(backend.rpc_calls, [])

        s0 = _make_base_state('14', in_combat=False)
        s1 = _make_base_state('14', in_combat=True)
        backend2 = FakeBackend([s0, s1])
        rep2 = execute_hearthstone(backend2, char_guid='14', sleep_fn=clock.sleep, clock_fn=clock)
        self.assertEqual(rep2['status'], 'aborted_in_combat_during_cast')

    def test_missing_hearthstone_and_rpc_error_and_mismatch(self):
        s_no_hs = _make_base_state('14', has_hearthstone=False)
        backend = FakeBackend([s_no_hs])
        clock = FakeClock()
        rep = execute_hearthstone(backend, char_guid='14', sleep_fn=clock.sleep, clock_fn=clock)
        self.assertEqual(rep['status'], 'hearthstone_not_in_bags')

        s0 = _make_base_state('14')
        backend_err = FakeBackend([s0], rpc_replies=[{'error': 'reviewed item required'}])
        rep_err = execute_hearthstone(backend_err, char_guid='14', sleep_fn=clock.sleep, clock_fn=clock)
        self.assertEqual(rep_err['status'], 'rpc_rejected')

        hb = {'map_id': 1, 'position': [1633.0, -4438.0, 15.7], 'source': 'character_homebind_db'}
        s_wrong = _make_base_state('14', extra_events=[
            {'sequence': 8, 'kind': 'teleport_ack', 'opcode': OP_TELEPORT_ACK, 'guid': '14',
             'position_xyzo': [-2300.0, -400.0, -9.0, 0.0]},
        ])
        backend_mm = FakeBackend([s0, s_wrong, s_wrong])
        rep_mm = execute_hearthstone(
            backend_mm, char_guid='14', expected_homebind=hb,
            post_teleport_settle=0.25, sleep_fn=clock.sleep, clock_fn=clock,
        )
        self.assertEqual(rep_mm['status'], 'hearthstone_position_mismatch')
        self.assertFalse(rep_mm['homebind_verification']['matched'])

    def test_inspect_transfer_aborted_and_inventory_failure(self):
        ev = inspect_hearthstone_events(
            [{'sequence': 10, 'kind': 'transfer_aborted', 'opcode': OP_TRANSFER_ABORTED, 'map': 1, 'reason': 2}],
            baseline_seq=5, self_guid='14',
        )
        self.assertIsNotNone(ev['transfer_aborted'])
        ev2 = inspect_hearthstone_events(
            [{'sequence': 11, 'opcode': OP_INVENTORY_CHANGE_FAILURE}],
            baseline_seq=5, self_guid='14',
        )
        self.assertIsNotNone(ev2['inventory_failure'])

    def test_verify_landing_map_mismatch(self):
        v = verify_landing_matches_homebind(0, [1633.0, -4438.0, 15.7], {'map_id': 1, 'position': [1633.0, -4438.0, 15.7]})
        self.assertFalse(v['matched'])
        self.assertFalse(v['map_match'])
        self.assertIsNone(v['distance_yd'])


if __name__ == '__main__':
    unittest.main()
