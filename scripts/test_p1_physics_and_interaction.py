"""Comprehensive offline unit tests for P1 client physics & interaction rules (P1-1 ~ P1-5 + C-08)."""
from __future__ import annotations

import base64
import math
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import MagicMock

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from agent_wow_bow_pull import bow_declined_before_shot, choose_pull_route
from agent_wow_session import PureNetworkBackend
from agent_wow_surface import (
    DISPLAY_ID_TO_RACE_GENDER,
    FallState,
    MotionSolver,
    RACE_GENDER_COLLISION_HEIGHT,
    SurfaceProvider,
    bind_character_profile_from_state,
    character_geometry_profile,
    check_line_of_sight,
    is_within_facing_cone,
    movement_control_block_reason,
    required_facing_angle,
    send_solved_follow_path,
    swim_safety_guard,
)
from agent_wow_target_loop import choose_from_scan
from agent_wow_worldstate import (
    IncrementalWorld,
    UNIT_FLAG_CONFUSED,
    UNIT_FLAG_DISABLE_MOVE,
    UNIT_FLAG_FLEEING,
    UNIT_FLAG_PACIFIED,
    UNIT_FLAG_SERVER_CONTROLLED,
    UNIT_FLAG_SILENCED,
    UNIT_FLAG_STUNNED,
    UNIT_FLAG_TAXI_FLIGHT,
    estimate_mirror_timer,
    mirror_timer_safety_status,
    replay,
)

AC_DBC = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/dbc')
if not AC_DBC.exists():
    AC_DBC = Path(r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\data\dbc')


def _pack_guid(guid: int) -> bytes:
    mask = 0
    raw = bytearray()
    for i in range(8):
        v = (guid >> (8 * i)) & 0xFF
        if v:
            mask |= 1 << i
            raw.append(v)
    return bytes([mask]) + bytes(raw)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def _build_create_player_packet(
    guid: int,
    xyzo: tuple[float, float, float, float],
    *,
    race: int = 2,
    class_id: int = 1,
    gender: int = 0,
    power_type: int = 1,
    display_id: int = 51,
    native_display_id: int = 51,
    scale_x: float = 1.0,
    unit_flags: int = 0,
    health: int = 100,
    max_health: int = 100,
) -> bytes:
    """Build a strict SMSG_UPDATE_OBJECT (0x0A9) CREATE_OBJECT2 packet for a player."""
    out = bytearray()
    out += struct.pack('<I', 1)  # 1 update block
    out += struct.pack('<B', 3)  # UPDATETYPE_CREATE_OBJECT2
    out += _pack_guid(guid)
    out += struct.pack('<B', 4)  # TYPEID_PLAYER
    # Movement block: UPDATEFLAG_LIVING (0x20)
    out += struct.pack('<H', 0x20)
    out += struct.pack('<IHI', 0, 0, 1000)  # mf, extra, clock
    out += struct.pack('<4f', *xyzo)
    out += struct.pack('<I', 0)  # fallTime
    out += struct.pack('<9f', 2.5, 7.0, 4.5, 4.7222, 2.5, 7.0, 4.5, 3.14159, 3.14159)
    # Fields block
    scale_u32 = struct.unpack('<I', struct.pack('<f', float(scale_x)))[0]
    bytes0 = (race & 0xFF) | ((class_id & 0xFF) << 8) | ((gender & 0xFF) << 16) | ((power_type & 0xFF) << 24)
    field_map = {
        4: scale_u32,         # OBJECT_FIELD_SCALE_X
        23: bytes0,           # UNIT_FIELD_BYTES_0 (0x17)
        24: health,           # UNIT_FIELD_HEALTH (0x18)
        32: max_health,       # UNIT_FIELD_MAXHEALTH (0x20)
        54: 10,               # UNIT_FIELD_LEVEL (0x36)
        59: unit_flags,       # UNIT_FIELD_FLAGS (0x3B)
        67: display_id,       # UNIT_FIELD_DISPLAYID (0x43)
        68: native_display_id,  # UNIT_FIELD_NATIVEDISPLAYID (0x44)
    }
    max_idx = max(field_map)
    num_masks = (max_idx // 32) + 1
    masks = [0] * num_masks
    for idx in field_map:
        masks[idx // 32] |= 1 << (idx % 32)
    out += struct.pack('<B', num_masks)
    for m in masks:
        out += struct.pack('<I', m)
    for idx in sorted(field_map):
        out += struct.pack('<I', field_map[idx] & 0xFFFFFFFF)
    return bytes(out)


def _build_values_update_packet(guid: int, field_map: dict[int, int]) -> bytes:
    out = bytearray()
    out += struct.pack('<I', 1)
    out += struct.pack('<B', 0)  # UPDATETYPE_VALUES
    out += _pack_guid(guid)
    max_idx = max(field_map)
    num_masks = (max_idx // 32) + 1
    masks = [0] * num_masks
    for idx in field_map:
        masks[idx // 32] |= 1 << (idx % 32)
    out += struct.pack('<B', num_masks)
    for m in masks:
        out += struct.pack('<I', m)
    for idx in sorted(field_map):
        out += struct.pack('<I', field_map[idx] & 0xFFFFFFFF)
    return bytes(out)


def _build_login_packet(map_id: int, xyzo: tuple[float, float, float, float]) -> bytes:
    return struct.pack('<I4f', map_id, *xyzo)


def _build_spell_start(caster_guid: int, spell_id: int, cast_time_ms: int, cast_count: int = 1) -> bytes:
    return (
        _pack_guid(caster_guid)
        + _pack_guid(caster_guid)
        + struct.pack('<BIII', cast_count, spell_id, 0, cast_time_ms)
    )


def _build_spell_go(caster_guid: int, spell_id: int, cast_count: int = 1) -> bytes:
    return (
        _pack_guid(caster_guid)
        + _pack_guid(caster_guid)
        + struct.pack('<BIIIBB', cast_count, spell_id, 0, 1234, 0, 0)
    )


class _CountingVMap:
    def __init__(self, los_fn):
        self._los_fn = los_fn
        self.los_calls: list[tuple[int, tuple[float, float, float], tuple[float, float, float]]] = []
        self.closed = False

    def query_heights(self, map_id, points, **kwargs):
        return [{'hit': False} for _ in points]

    def line_of_sight(self, map_id, start, end):
        self.los_calls.append((map_id, start, end))
        return self._los_fn(map_id, start, end)

    def close(self):
        self.closed = True


class _FlatTerrain:
    def __init__(self, ground_z: float = 10.0, liquid_z: float | None = None):
        self.ground_z = ground_z
        self.liquid_z = liquid_z

    def terrain_sample(self, x: float, y: float):
        depth = max(0.0, self.liquid_z - self.ground_z) if self.liquid_z is not None else 0.0
        return {
            'ground_z': self.ground_z,
            'normal_z': 1.0,
            'slope_deg': 0.0,
            'liquid_z': self.liquid_z,
            'liquid_kind': 1 if self.liquid_z is not None else None,
            'water_depth': depth,
        }


class P1LineOfSightTests(unittest.TestCase):
    def test_vmap_los_uses_bound_eye_height_and_caches_queries(self):
        vmap = _CountingVMap(lambda mid, a, b: b[0] < 50.0)
        provider = SurfaceProvider(map_id=1, vmap_client=vmap)
        solver = MotionSolver(provider)
        solver.bind_character_profile(race=7, gender=0)  # Gnome M: eye_height=1.2144

        self.assertTrue(solver.line_of_sight((0, 0, 10), (20, 0, 10)))
        self.assertEqual(len(vmap.los_calls), 1)
        self.assertAlmostEqual(vmap.los_calls[0][1][2], 10.0 + 1.2144, places=3)
        self.assertAlmostEqual(vmap.los_calls[0][2][2], 10.0 + 1.5, places=3)

        # Second call within same 0.25-yd quantization bucket hits cache (no extra raycast).
        self.assertTrue(solver.line_of_sight((0.02, 0.01, 10.0), (20.01, 0.0, 10.0)))
        self.assertEqual(len(vmap.los_calls), 1)

        # Blocked target behind obstacle.
        self.assertFalse(solver.line_of_sight((0, 0, 10), (60, 0, 10)))
        self.assertEqual(len(vmap.los_calls), 2)

        # Clear cache invalidates previous entry.
        provider.clear_los_cache()
        self.assertTrue(solver.line_of_sight((0, 0, 10), (20, 0, 10)))
        self.assertEqual(len(vmap.los_calls), 3)

    def test_los_graceful_degradation_when_vmap_absent_or_mocked(self):
        provider = SurfaceProvider(map_id=1)
        solver = MotionSolver(provider)
        self.assertIsNone(solver.line_of_sight((0, 0, 10), (20, 0, 10)))
        self.assertIsNone(check_line_of_sight(None, (0, 0, 10), (20, 0, 10)))
        fake_backend = MagicMock()  # bare auto-created Mock attributes
        self.assertIsNone(check_line_of_sight(fake_backend, (0, 0, 10), (20, 0, 10)))

    def test_bow_pull_rejects_blocked_los_and_allows_clear_or_none(self):
        here = [0.0, 0.0, 10.0]
        target = [20.0, 0.0, 10.0]
        hostile = {'neighbor': 'n1', 'entry': 7132}
        blockers_at = lambda p: [hostile] if p[0] > 10 else []

        # Clear LoS -> bow
        self.assertEqual(
            choose_pull_route(here, target, blockers_at, {7132}, los_check=lambda a, b: True),
            ('bow', ['n1'], []),
        )
        # VMap unavailable (None) -> degrades safely to bow
        self.assertEqual(
            choose_pull_route(here, target, blockers_at, {7132}, los_check=lambda a, b: None),
            ('bow', ['n1'], []),
        )
        # Occluded behind wall/boulder (False) -> skip with no_line_of_sight
        self.assertEqual(
            choose_pull_route(here, target, blockers_at, {7132}, los_check=lambda a, b: False),
            ('skip', ['n1'], [{'reason': 'no_line_of_sight'}]),
        )
        self.assertTrue(bow_declined_before_shot('bow_no_line_of_sight'))

    def test_choose_from_scan_prefers_clear_los_lazily_without_full_scan(self):
        # Keep > CROWD_RADIUS (8.0 yd) apart so ranking is strictly distance-ordered (10 < 19 < 30).
        near_wall = (10.0, {'guid': 'wall_mob', 'level': 10, 'in_combat': False}, [10.0, 0.0, 10.0], 'scan')
        mid_clear = (19.0, {'guid': 'clear_mob', 'level': 10, 'in_combat': False}, [19.0, 0.0, 10.0], 'scan')
        far_untested = (30.0, {'guid': 'far_mob', 'level': 10, 'in_combat': False}, [30.0, 0.0, 10.0], 'scan')
        calls = []

        def los_fn(origin, pos):
            calls.append(pos[0])
            return pos[0] != 10.0

        picked = choose_from_scan(
            [far_untested, near_wall, mid_clear],
            player_level=10,
            origin=[0.0, 0.0, 10.0],
            los_check=los_fn,
        )
        self.assertEqual(picked[1]['guid'], 'clear_mob')
        # Lazy evaluation: checked wall_mob (10.0 -> False), then clear_mob (19.0 -> True), NEVER queried far_mob (30.0)!
        self.assertEqual(calls, [10.0, 19.0])

        # All occluded: require_los=True returns None, require_los=False falls back to best ranked.
        self.assertIsNone(choose_from_scan(
            [near_wall], player_level=10, origin=[0.0, 0.0, 10.0],
            los_check=lambda a, b: False, require_los=True,
        ))
        self.assertEqual(
            choose_from_scan(
                [near_wall], player_level=10, origin=[0.0, 0.0, 10.0],
                los_check=lambda a, b: False, require_los=False,
            )[1]['guid'],
            'wall_mob',
        )


class P1AllRaceGeometryTests(unittest.TestCase):
    def test_all_20_playable_race_gender_profiles_and_blood_elf_display_ids(self):
        self.assertEqual(len(RACE_GENDER_COLLISION_HEIGHT), 20)
        self.assertEqual(len(DISPLAY_ID_TO_RACE_GENDER), 20)
        # Verified against ChrRaces.dbc: Blood Elf Male = 15476, Female = 15475
        self.assertEqual(DISPLAY_ID_TO_RACE_GENDER[15476], (10, 0))
        self.assertEqual(DISPLAY_ID_TO_RACE_GENDER[15475], (10, 1))
        # Verified against CreatureDisplayInfo.dbc (scale=1.15) * CreatureModelData.dbc (1.056) = 1.2144
        gnome = character_geometry_profile(display_id=1563)
        self.assertAlmostEqual(gnome['collision_height'], 1.2144, places=4)
        self.assertAlmostEqual(gnome['eye_height'], 1.2144, places=4)
        self.assertAlmostEqual(gnome['swim_depth'], 0.9108, places=4)
        tauren_f = character_geometry_profile(race=6, gender=1)
        self.assertAlmostEqual(tauren_f['collision_height'], 2.6388, places=4)
        self.assertAlmostEqual(tauren_f['swim_depth'], 1.9791, places=4)
        # Scale modifier (OBJECT_FIELD_SCALE_X) applies per Unit.cpp:17158
        scaled = character_geometry_profile(race=2, gender=0, scale=1.2)
        self.assertAlmostEqual(scaled['collision_height'], round(2.0310 * 1.2, 4), places=4)

    @unittest.skipUnless(
        (AC_DBC / 'ChrRaces.dbc').exists()
        and (AC_DBC / 'CreatureDisplayInfo.dbc').exists()
        and (AC_DBC / 'CreatureModelData.dbc').exists(),
        'Local AzerothCore DBC files not available',
    )
    def test_table_matches_local_azerothcore_dbc_files_exactly(self):
        def _load(path: Path):
            raw = path.read_bytes()
            magic, nrec, nf, rs, ss = struct.unpack_from('<4s4I', raw, 0)
            self.assertEqual(magic, b'WDBC')
            return nrec, rs, raw[20:20 + nrec * rs]

        n1, rs1, b1 = _load(AC_DBC / 'ChrRaces.dbc')
        races = {}
        for i in range(n1):
            rid = struct.unpack_from('<I', b1, i * rs1)[0]
            if rid in (1, 2, 3, 4, 5, 6, 7, 8, 10, 11):
                races[rid] = struct.unpack_from('<2I', b1, i * rs1 + 16)
        n2, rs2, b2 = _load(AC_DBC / 'CreatureDisplayInfo.dbc')
        disp = {
            struct.unpack_from('<I', b2, i * rs2)[0]: (
                struct.unpack_from('<I', b2, i * rs2 + 4)[0],
                struct.unpack_from('<f', b2, i * rs2 + 16)[0],
            )
            for i in range(n2)
        }
        n3, rs3, b3 = _load(AC_DBC / 'CreatureModelData.dbc')
        models = {
            struct.unpack_from('<I', b3, i * rs3)[0]: (
                struct.unpack_from('<f', b3, i * rs3 + 16)[0],
                struct.unpack_from('<f', b3, i * rs3 + 15 * 4)[0],
            )
            for i in range(n3)
        }
        for rid, (mm, mf) in races.items():
            for gender, did in ((0, mm), (1, mf)):
                self.assertEqual(DISPLAY_ID_TO_RACE_GENDER[did], (rid, gender))
                mid, dsc = disp[did]
                msc, ch = models[mid]
                expected = round(dsc * msc * ch, 4)
                self.assertAlmostEqual(RACE_GENDER_COLLISION_HEIGHT[(rid, gender)], expected, places=3)

    def test_worldstate_and_session_autobind_race_gender_display_id(self):
        # Gnome Female (race=7, gender=1, displayId=1564, scale_x=1.0)
        pkts = [
            {'sequence': 1, 'monotonic_ms': 10, 'opcode': 0x236,
             'payload_base64': _b64(_build_login_packet(1, (100.0, 200.0, 10.0, 0.0)))},
            {'sequence': 2, 'monotonic_ms': 20, 'opcode': 0x0A9,
             'payload_base64': _b64(_build_create_player_packet(
                 9, (100.0, 200.0, 10.0, 0.0), race=7, gender=1, display_id=1564, native_display_id=1564, scale_x=1.0,
             ))},
        ]
        world = IncrementalWorld('s1', '9')
        state = world.apply(pkts)
        me = state['self']
        self.assertEqual(me['race_id'], 7)
        self.assertEqual(me['gender'], 1)
        self.assertEqual(me['display_id'], 1564)
        self.assertEqual(me['native_display_id'], 1564)
        self.assertAlmostEqual(me['scale_x'], 1.0, places=4)

        backend = PureNetworkBackend('test_autobind', self_guid='9')
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FlatTerrain(10.0)
        backend.surface_solver = MotionSolver(provider)
        prof = bind_character_profile_from_state(backend, state)
        self.assertIsNotNone(prof)
        self.assertAlmostEqual(backend.surface_solver.swim_depth, 0.9108, places=4)
        self.assertAlmostEqual(backend.surface_solver.eye_height, 1.2144, places=4)
        self.assertAlmostEqual(backend.swim_depth, 0.9108, places=4)
        self.assertAlmostEqual(backend.eye_height, 1.2144, places=4)


class P1ControlStateAndCastLockTests(unittest.TestCase):
    def test_unit_flags_and_client_control_update_pause_movement(self):
        world = IncrementalWorld('s_cc', '9')
        state = world.apply([
            {'sequence': 1, 'monotonic_ms': 10, 'opcode': 0x236,
             'payload_base64': _b64(_build_login_packet(1, (0.0, 0.0, 10.0, 0.0)))},
            {'sequence': 2, 'monotonic_ms': 20, 'opcode': 0x0A9,
             'payload_base64': _b64(_build_create_player_packet(
                 9, (0.0, 0.0, 10.0, 0.0), unit_flags=UNIT_FLAG_STUNNED | UNIT_FLAG_PACIFIED,
             ))},
        ])
        me = state['self']
        self.assertTrue(me['stunned'])
        self.assertTrue(me['pacified'])
        self.assertTrue(me['crowd_controlled'])
        self.assertTrue(me['movement_blocked'])
        self.assertEqual(movement_control_block_reason(state), 'stunned')

        # send_solved_follow_path MUST pause without issuing any RPC or fabricating coordinates!
        backend = PureNetworkBackend('test_cc', self_guid='9')
        backend.state = state
        backend.submitted_position = [0.0, 0.0, 10.0]
        backend.rpc = MagicMock()
        reply, info = send_solved_follow_path(backend, [{'x': 5.0, 'y': 0.0, 'z': 10.0}])
        backend.rpc.assert_not_called()
        self.assertEqual(info.get('paused_by_control'), 'stunned')
        self.assertEqual(reply['result']['submittedPosition'], [0.0, 0.0, 10.0])

        # Also PureNetworkBackend._send_path pauses without RPC!
        replies, err = backend._send_path([{'x': 5.0, 'y': 0.0, 'z': 10.0}])
        self.assertEqual(replies, [])
        self.assertEqual(err, 'control_blocked: stunned')
        backend.rpc.assert_not_called()

        # Clear STUNNED, leave PACIFIED only -> movement is allowed (can still run/retreat while pacified).
        state2 = world.apply([
            {'sequence': 3, 'monotonic_ms': 30, 'opcode': 0x0A9,
             'payload_base64': _b64(_build_values_update_packet(9, {59: UNIT_FLAG_PACIFIED}))},
        ])
        self.assertFalse(state2['self']['stunned'])
        self.assertTrue(state2['self']['pacified'])
        self.assertFalse(state2['self']['movement_blocked'])
        self.assertIsNone(movement_control_block_reason(state2))

        # CONFUSED, FLEEING, DISABLE_MOVE, SERVER_CONTROLLED, TAXI_FLIGHT all block movement.
        for seq, flag, expected in (
            (4, UNIT_FLAG_CONFUSED, 'confused'),
            (5, UNIT_FLAG_FLEEING, 'fleeing'),
            (6, UNIT_FLAG_DISABLE_MOVE, 'disable_move'),
            (7, UNIT_FLAG_SERVER_CONTROLLED, 'server_controlled'),
            (8, UNIT_FLAG_TAXI_FLIGHT, 'taxi_flight'),
        ):
            st_f = world.apply([
                {'sequence': seq, 'monotonic_ms': seq * 10, 'opcode': 0x0A9,
                 'payload_base64': _b64(_build_values_update_packet(9, {59: flag}))},
            ])
            self.assertEqual(movement_control_block_reason(st_f), expected)

        # Clear flags, then test SMSG_CLIENT_CONTROL_UPDATE (0x159) allow_move=0 -> blocks, allow_move=1 -> unblocks.
        st_clr = world.apply([
            {'sequence': 9, 'monotonic_ms': 90, 'opcode': 0x0A9,
             'payload_base64': _b64(_build_values_update_packet(9, {59: 0}))},
            {'sequence': 10, 'monotonic_ms': 100, 'opcode': 0x159,
             'payload_base64': _b64(_pack_guid(9) + b'\x00')},
        ])
        self.assertTrue(st_clr['self']['client_control_disabled'])
        self.assertEqual(movement_control_block_reason(st_clr), 'client_control_disabled')

        st_ok = world.apply([
            {'sequence': 11, 'monotonic_ms': 110, 'opcode': 0x159,
             'payload_base64': _b64(_pack_guid(9) + b'\x01')},
        ])
        self.assertFalse(st_ok['self']['client_control_disabled'])
        self.assertIsNone(movement_control_block_reason(st_ok))

    def test_cast_lock_and_facing_cone_c08(self):
        world = IncrementalWorld('s_cast', '9')
        st = world.apply([
            {'sequence': 1, 'monotonic_ms': 100, 'opcode': 0x236,
             'payload_base64': _b64(_build_login_packet(1, (0.0, 0.0, 10.0, 0.0)))},
            {'sequence': 2, 'monotonic_ms': 110, 'opcode': 0x0A9,
             'payload_base64': _b64(_build_create_player_packet(9, (0.0, 0.0, 10.0, 0.0)))},
            {'sequence': 3, 'monotonic_ms': 1000, 'opcode': 0x131,
             'payload_base64': _b64(_build_spell_start(9, 116, 1500))},
        ])
        self.assertTrue(st['self']['casting'])
        self.assertEqual(movement_control_block_reason(st, now_monotonic_ms=1500), 'casting')
        # After cast duration elapses, no longer blocks even if 0x132 lagged.
        self.assertIsNone(movement_control_block_reason(st, now_monotonic_ms=2600))
        # On 0x132 SMSG_SPELL_GO, active_cast clears immediately.
        st2 = world.apply([
            {'sequence': 4, 'monotonic_ms': 1600, 'opcode': 0x132,
             'payload_base64': _b64(_build_spell_go(9, 116))},
        ])
        self.assertFalse(st2['self']['casting'])
        self.assertIsNone(movement_control_block_reason(st2, now_monotonic_ms=1600))

        # +/- 90 deg front cone (Spell.cpp:7102)
        self.assertTrue(is_within_facing_cone([0, 0, 0, 0.0], [10, 0, 0]))
        self.assertTrue(is_within_facing_cone([0, 0, 0, 0.0], [1, 1, 0]))
        self.assertFalse(is_within_facing_cone([0, 0, 0, 0.0], [-10, 0, 0]))
        self.assertAlmostEqual(required_facing_angle([0, 0, 0], [0, 5, 0]), math.pi / 2.0, places=5)


class P1MirrorTimersAndSwimSafetyTests(unittest.TestCase):
    def test_mirror_timer_start_pause_stop_and_environmental_damage(self):
        world = IncrementalWorld('s_mt', '9')
        # SMSG_START_MIRROR_TIMER (0x1D9): BREATH(1), value=60000ms, max=60000ms, scale=-1, paused=0, spell=0
        start_breath = struct.pack('<IIIiBI', 1, 60000, 60000, -1, 0, 0)
        st1 = world.apply([
            {'sequence': 1, 'monotonic_ms': 1000, 'opcode': 0x236,
             'payload_base64': _b64(_build_login_packet(1, (0.0, 0.0, 0.0, 0.0)))},
            {'sequence': 2, 'monotonic_ms': 1000, 'opcode': 0x0A9,
             'payload_base64': _b64(_build_create_player_packet(9, (0.0, 0.0, 0.0, 0.0)))},
            {'sequence': 3, 'monotonic_ms': 2000, 'opcode': 0x1D9,
             'payload_base64': _b64(start_breath)},
        ])
        self.assertIn('breath', st1['mirror_timers'])
        # 50s elapsed -> 10s left (< 15s threshold) -> must_surface!
        est_50s = estimate_mirror_timer(st1['mirror_timers']['breath'], now_monotonic_ms=52000)
        self.assertAlmostEqual(est_50s['remaining_seconds'], 10.0, places=2)
        safety_low = mirror_timer_safety_status(st1, now_monotonic_ms=52000)
        self.assertFalse(safety_low['safe'])
        self.assertTrue(safety_low['must_surface'])
        self.assertTrue(safety_low['need_surface_or_shore'])

        # SMSG_PAUSE_MIRROR_TIMER (0x1DA): pause at t=22000ms (40s remaining, frozen).
        st2 = world.apply([
            {'sequence': 4, 'monotonic_ms': 22000, 'opcode': 0x1DA,
             'payload_base64': _b64(struct.pack('<IB', 1, 1))},
        ])
        est_paused = estimate_mirror_timer(st2['mirror_timers']['breath'], now_monotonic_ms=99999)
        self.assertTrue(est_paused['paused'])
        self.assertEqual(est_paused['current_ms'], 40000)
        self.assertTrue(mirror_timer_safety_status(st2, now_monotonic_ms=99999)['safe'])

        # SMSG_STOP_MIRROR_TIMER (0x1DB): removes active breath timer.
        st3 = world.apply([
            {'sequence': 5, 'monotonic_ms': 25000, 'opcode': 0x1DB,
             'payload_base64': _b64(struct.pack('<I', 1))},
        ])
        self.assertNotIn('breath', st3['mirror_timers'])

        # SMSG_ENVIRONMENTAL_DAMAGE_LOG (0x1FC): lava damage (type=3, amount=650).
        st4 = world.apply([
            {'sequence': 6, 'monotonic_ms': 30000, 'opcode': 0x1FC,
             'payload_base64': _b64(struct.pack('<QBIII', 9, 3, 650, 0, 0))},
        ])
        safety_lava = mirror_timer_safety_status(st4, now_monotonic_ms=31000)
        self.assertTrue(safety_lava['in_hazard_liquid'])
        self.assertTrue(safety_lava['need_surface_or_shore'])

    def test_swim_safety_guard_blocks_deep_dive_and_allows_surfacing_or_shore(self):
        world = IncrementalWorld('s_swim', '9')
        # Breath with only 8 seconds left!
        st_breath = world.apply([
            {'sequence': 1, 'monotonic_ms': 1000, 'opcode': 0x1D9,
             'payload_base64': _b64(struct.pack('<IIIiBI', 1, 8000, 60000, -1, 0, 0))},
        ])
        backend = PureNetworkBackend('test_swim_guard', self_guid='9')
        backend.state = st_breath
        backend.allow_swim = True
        backend.submitted_position = [0.0, 0.0, 5.0]
        backend.rpc = MagicMock()

        # Diving deeper (5.0 -> 2.0) while breath is 8s -> MUST BLOCK!
        g_dive = swim_safety_guard(backend, [{'x': 2.0, 'y': 0.0, 'z': 2.0}], [True], origin=[0.0, 0.0, 5.0])
        self.assertFalse(g_dive['allow'])
        self.assertTrue(g_dive['need_surface_or_shore'])

        # Rising toward surface (5.0 -> 8.5) -> MUST ALLOW!
        g_rise = swim_safety_guard(backend, [{'x': 2.0, 'y': 0.0, 'z': 8.5}], [True], origin=[0.0, 0.0, 5.0])
        self.assertTrue(g_rise['allow'])

        # Fatigue with only 10s left -> blocks pure deep-water swim, allows path exiting onto shore!
        world2 = IncrementalWorld('s_fat', '9')
        st_fat = world2.apply([
            {'sequence': 1, 'monotonic_ms': 1000, 'opcode': 0x1D9,
             'payload_base64': _b64(struct.pack('<IIIiBI', 0, 10000, 60000, -1, 0, 0))},
        ])
        backend.state = st_fat
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FlatTerrain(ground_z=0.0, liquid_z=10.0)
        backend.surface_solver = MotionSolver(provider)

        reply, info = send_solved_follow_path(
            backend, [{'x': 5.0, 'y': 0.0, 'z': 8.5}], allow_swim=True, origin=[0.0, 0.0, 8.5],
        )
        self.assertEqual(reply.get('error'), 'mirror_timer_safety_abort')
        self.assertTrue(info.get('need_surface_or_shore'))
        backend.rpc.assert_not_called()

        # Shore return (ends with swim=False) is allowed by swim_safety_guard!
        g_shore = swim_safety_guard(
            backend,
            [{'x': 2.0, 'y': 0.0, 'z': 8.5}, {'x': 5.0, 'y': 0.0, 'z': 10.2}],
            [True, False],
            origin=[0.0, 0.0, 8.5],
        )
        self.assertTrue(g_shore['allow'])


class P1CrossMapTransferTests(unittest.TestCase):
    def test_transfer_pending_new_world_switches_map_and_rebuilds_solver(self):
        world = IncrementalWorld('s_map', '9')
        st1 = world.apply([
            {'sequence': 1, 'monotonic_ms': 10, 'opcode': 0x236,
             'payload_base64': _b64(_build_login_packet(1, (1600.0, -4400.0, 20.0, 1.0)))},
            {'sequence': 2, 'monotonic_ms': 20, 'opcode': 0x0A9,
             'payload_base64': _b64(_build_create_player_packet(
                 9, (1600.0, -4400.0, 20.0, 1.0), race=6, gender=1, display_id=60, native_display_id=60,
             ))},
            {'sequence': 3, 'monotonic_ms': 30, 'opcode': 0x1D9,
             'payload_base64': _b64(struct.pack('<IIIiBI', 1, 50000, 60000, -1, 0, 0))},
        ])
        self.assertEqual(st1['current_map'], 1)
        self.assertIn('breath', st1['mirror_timers'])

        # 1. SMSG_TRANSFER_PENDING (0x03F) to Eastern Kingdoms (map 0) blocks movement!
        st2 = world.apply([
            {'sequence': 4, 'monotonic_ms': 40, 'opcode': 0x03F,
             'payload_base64': _b64(struct.pack('<I', 0))},
        ])
        self.assertTrue(st2['transfer_pending'])
        self.assertEqual(movement_control_block_reason(st2), 'transfer_pending')

        # 2. SMSG_NEW_WORLD (0x03E) lands on map 0 at Elwynn Forest (-8949.95, -132.49, 83.53, 0.0).
        st3 = world.apply([
            {'sequence': 5, 'monotonic_ms': 50, 'opcode': 0x03E,
             'payload_base64': _b64(struct.pack('<I4f', 0, -8949.95, -132.49, 83.53, 0.0))},
        ])
        self.assertFalse(st3['transfer_pending'])
        self.assertEqual(st3['current_map'], 0)
        self.assertEqual(st3['login']['map'], 0)
        self.assertAlmostEqual(st3['login']['position_xyzo'][0], -8949.95, places=2)
        self.assertEqual(st3['mirror_timers'], {})
        self.assertEqual(len(st3['visible_objects']), 1)  # only self retained

        # 3. PureNetworkBackend.handle_new_world clears fall_state/caches, closes old solver, rebuilds for map 0!
        backend = PureNetworkBackend('test_new_world', self_guid='9')
        backend.state = st3
        old_vmap = _CountingVMap(lambda m, a, b: True)
        old_provider = SurfaceProvider(map_id=1, vmap_client=old_vmap)
        old_provider.terrain = _FlatTerrain(20.0)
        backend.surface_solver = MotionSolver(old_provider)
        backend.current_map_id = 1
        backend.fall_state = FallState(active=True, vz=-15.0, fall_time_ms=800)
        backend.outbound_route = [{'x': 1605.0, 'y': -4400.0, 'z': 20.0}]

        built_maps: list[int] = []

        def fake_build(map_id, state=None):
            built_maps.append(int(map_id))
            p = SurfaceProvider(map_id=int(map_id))
            p.terrain = _FlatTerrain(83.53)
            return MotionSolver(p)

        backend._build_surface_solver = fake_build
        res = backend.handle_new_world(0, [-8949.95, -132.49, 83.53, 0.0], settle=False)
        self.assertTrue(res['map_changed'])
        self.assertTrue(old_vmap.closed)
        self.assertEqual(built_maps, [0])
        self.assertEqual(backend.current_map_id, 0)
        self.assertEqual(backend.surface_solver.map_id, 0)
        self.assertIsNone(backend.fall_state)
        self.assertEqual(backend.outbound_route, [])
        self.assertAlmostEqual(backend.submitted_position[0], -8949.95, places=2)
        # Preserved Tauren Female DBC swim_depth (1.9791) on newly rebuilt map-0 solver!
        self.assertAlmostEqual(backend.surface_solver.swim_depth, 1.9791, places=4)

    def test_transfer_pending_transport_and_aborted_packets_and_midpath_stun_abort(self):
        # 12-byte SMSG_TRANSFER_PENDING (on transport) & 6-byte SMSG_TRANSFER_ABORTED (with arg)
        res = replay({
            'session_id': 's_tr',
            'self_guid': '9',
            'capture_complete': True,
            'packets': [
                {'sequence': 1, 'monotonic_ms': 10, 'opcode': 0x03F,
                 'payload_base64': _b64(struct.pack('<3I', 0, 176495, 1))},
                {'sequence': 2, 'monotonic_ms': 20, 'opcode': 0x040,
                 'payload_base64': _b64(struct.pack('<IBB', 0, 3, 2))},
            ],
        })
        self.assertEqual(res['status'], 'PASS')
        self.assertFalse(res['transfer_pending'])
        self.assertEqual(res['event_log'][0]['transport_entry'], 176495)
        self.assertEqual(res['event_log'][0]['orig_map'], 1)
        self.assertEqual(res['event_log'][1]['arg'], 2)

        # Mid-path stun arriving in drain_between_chunks_fn immediately halts remaining subchunks!
        backend = PureNetworkBackend('test_mid_stun', self_guid='9')
        provider = SurfaceProvider(map_id=1)
        provider.terrain = _FlatTerrain(10.0)
        backend.surface_solver = MotionSolver(provider)
        backend.submitted_position = [0.0, 0.0, 10.0]
        backend.state = {'self': {'control_state': {'stunned': False}}}
        sent_chunks = []

        def fake_rpc(method, params):
            sent_chunks.append(params['points'])
            ep = params['points'][-1]
            return {'result': {'submittedPosition': [ep['x'], ep['y'], ep['z']]}}

        backend.rpc = fake_rpc

        def drain_apply_stun():
            backend.state = {'self': {'control_state': {'stunned': True}}}

        pts = [{'x': float(i * 2), 'y': 0.0, 'z': 10.0} for i in range(1, 25)]  # 48 yd -> 2 subchunks at target_length=25
        _reply, info = send_solved_follow_path(
            backend, pts, target_length=25.0, drain_between_chunks_fn=drain_apply_stun,
        )
        self.assertEqual(len(sent_chunks), 1)
        self.assertEqual(info.get('paused_by_control'), 'stunned')


if __name__ == '__main__':
    unittest.main()
