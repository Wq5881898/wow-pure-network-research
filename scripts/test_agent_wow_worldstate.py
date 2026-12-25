"""Replay real capture and reject corrupted, oversized and incomplete streams."""
import base64
import copy
import json
import struct
import unittest
import zlib
from pathlib import Path

from agent_wow_worldstate import (
    DecodeError,
    GAMEOBJECT_BYTES_1,
    GAMEOBJECT_DISPLAYID,
    GAMEOBJECT_FLAGS,
    GAMEOBJECT_TYPE_BUTTON,
    GAMEOBJECT_TYPE_DOOR,
    GAMEOBJECT_TYPE_TRAPDOOR,
    GO_FLAG_DESTROYED,
    GO_FLAG_LOCKED,
    GO_STATE_ACTIVE,
    GO_STATE_ACTIVE_ALTERNATIVE,
    GO_STATE_READY,
    IncrementalWorld,
    MAX_BYTES,
    MAX_SHEATH_STATE,
    Reader,
    SHEATH_STATE_MELEE,
    SHEATH_STATE_RANGED,
    SHEATH_STATE_UNARMED,
    TYPEID_GAMEOBJECT,
    UNIT_FIELD_BYTES_1,
    UNIT_FIELD_BYTES_2,
    UNIT_STAND_STATE_KNEEL,
    UNIT_STAND_STATE_SIT,
    UNIT_STAND_STATE_SLEEP,
    UNIT_STAND_STATE_STAND,
    attack_stop,
    attacker_state,
    creature_query,
    decode_gameobject_bytes1,
    decompress,
    door_blocks_segment,
    loot_packet,
    monster_move,
    nearby_closed_doors,
    quest_packet,
    replay,
    updates,
)


class DecoderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trace = json.loads((Path(__file__).resolve().parents[1] / "results/pure_network/agent_wow_capture_20261021_run01.json.packets.json").read_text())

    def test_real_replay_and_independent_position(self):
        a, b = replay(self.trace), replay(self.trace)
        self.assertEqual(a, b)
        self.assertEqual(a["status"], "PASS")
        self.assertEqual(a["self"]["movement"]["position_xyzo"], a["login"]["position_xyzo"])
        self.assertEqual((a["self"]["level"], a["self"]["health"], a["self"]["max_health"]), (1, 70, 70))
        self.assertTrue(any(o.get("type_id") == 3 for o in a["visible_objects"]))

    def test_all_real_update_prefixes_rejected(self):
        for p in self.trace["packets"]:
            if p["opcode"] not in (0xa9, 0x1f6): continue
            raw = base64.b64decode(p["payload_base64"])
            raw = decompress(raw) if p["opcode"] == 0x1f6 else raw
            for n in range(len(raw)):
                with self.assertRaises(DecodeError): updates(raw[:n])

    def test_compression_bounds_and_trailing_stream(self):
        for raw in (struct.pack("<I", MAX_BYTES+1)+zlib.compress(b"a"),
                    struct.pack("<I", 1)+zlib.compress(b"ab"),
                    struct.pack("<I", 1)+zlib.compress(b"a")+b"extra"):
            with self.assertRaises(DecodeError): decompress(raw)

    def test_sequence_gap_and_corruption_mark_incomplete(self):
        trace = copy.deepcopy(self.trace)
        trace["packets"][2]["sequence"] += 1
        self.assertEqual(replay(trace)["status"], "INCOMPLETE")
        trace = copy.deepcopy(self.trace)
        trace["packets"][1]["payload_base64"] = "!!!"
        self.assertTrue(replay(trace)["errors"])

    def test_packed_guid_and_unknown_update(self):
        self.assertEqual(Reader(bytes([0x81, 9, 0xf1])).guid(), str(9+(0xf1<<56)))
        with self.assertRaises(DecodeError): updates(struct.pack("<I", 1)+b"\xff")

    def test_real_creature_queries_and_truncation(self):
        path = Path(__file__).resolve().parents[1] / "results/pure_network/agent_wow_bridge_run02.packets.json"
        trace = json.loads(path.read_text())
        decoded = replay(trace)
        self.assertEqual(decoded["status"], "PASS")
        self.assertEqual(decoded["creature_templates"]["3143"]["name"], "Gornek")
        self.assertFalse(decoded["creature_templates"]["2147483647"]["found"])
        for p in trace["packets"]:
            if p["opcode"] != 0x61: continue
            raw = base64.b64decode(p["payload_base64"])
            for n in range(len(raw)):
                with self.assertRaises(DecodeError): creature_query(raw[:n])

    def test_real_movement_and_truncation(self):
        trace = json.loads((Path(__file__).resolve().parents[1]/"results/pure_network/agent_wow_bridge_run05_motion.packets.json").read_text())
        state = replay(trace)
        self.assertEqual(state["status"], "PASS")
        self.assertEqual(len(state["motions"]), 2)
        for p in trace["packets"]:
            if p["opcode"] != 0xdd: continue
            raw = base64.b64decode(p["payload_base64"])
            motion = monster_move(raw)
            self.assertGreater(motion["duration_ms"], 0)
            self.assertEqual(motion["path_xyz"][0], motion["start_xyz"])
            for n in range(len(raw)):
                with self.assertRaises(DecodeError): monster_move(raw[:n])

    def test_motion_stop_and_signed_packed_offsets(self):
        prefix = b"\x01\x09\x00" + struct.pack("<3fIB", 0, 0, 0, 7, 1)
        self.assertTrue(monster_move(prefix)["stopped"])
        prefix = prefix[:-1]+b"\x00"
        # Midpoint (2,2,2) minus signed offsets (-1,+1,-.5).
        packed = (2044 | (4 << 11) | (1022 << 22))
        raw = prefix+struct.pack("<III3fI",0,1000,2,4,4,4,packed)
        self.assertEqual(monster_move(raw)["path_xyz"][1],[3,1,2.5])

    def test_attack_samples(self):
        trace=json.loads((Path(__file__).resolve().parents[1]/"results/pure_network/agent_wow_bridge_run18_attack_stop.packets.json").read_text())
        state=replay(trace)
        stops=[e for e in state["event_log"] if e.get("kind")=="attack_stop"]
        hits=[e for e in state["event_log"] if e.get("kind")=="attacker_state"]
        self.assertTrue(stops);self.assertFalse(hits)
        self.assertEqual(stops[0]["attack"]["attacker_guid"],"9")

    def test_actual_outgoing_damage_and_all_hit_prefixes(self):
        trace=json.loads((Path(__file__).resolve().parents[1]/"results/pure_network/agent_wow_bridge_run15_attack.packets.json").read_text())
        hits=[]
        for p in trace['packets']:
            if p['opcode']!=0x14a:continue
            raw=base64.b64decode(p['payload_base64'])
            hit=attacker_state(raw);hits.append(hit)
            for n in range(len(raw)):
                with self.assertRaises(DecodeError):attacker_state(raw[:n])
        outgoing=[h for h in hits if h['attacker_guid']=='9']
        self.assertEqual(outgoing[0]['full_damage'],11)
        self.assertEqual(outgoing[0]['target_guid'],'17379391013998560059')

    def test_damage_optional_flags_from_local_unit_header(self):
        # FULL_ABSORB|PARTIAL_RESIST|BLOCK|RAGE_GAIN; flags match Unit.h.
        flags=0x20|0x100|0x2000|0x800000
        raw=struct.pack('<I',flags)+b'\x01\x09\x01\x0a'
        raw+=struct.pack('<IIBIfI',3,0,1,1,3.,3)
        raw+=struct.pack('<II',2,1)+struct.pack('<BIIII',1,0,0,4,0)
        parsed=attacker_state(raw)
        self.assertEqual(parsed['absorbs'],[2]);self.assertEqual(parsed['resists'],[1]);self.assertEqual(parsed['blocked'],4)

    def test_real_kill_and_combat_end(self):
        trace=json.loads((Path(__file__).resolve().parents[1]/'results/pure_network/agent_wow_bridge_run23_combat_phases.packets.json').read_text())
        state=replay(trace)
        self.assertEqual(state['status'],'PASS')
        self.assertIs(state['self']['in_combat'],False)
        target=next(o for o in state['visible_objects'] if o['guid']=='17379391013998560059')
        self.assertEqual(target['health'],0)
        hits=[e['attack'] for e in state['event_log'] if e['kind']=='attacker_state' and e['attack']['attacker_guid']=='9']
        self.assertEqual([h['full_damage'] for h in hits],[11,12,12,12])
        self.assertEqual(hits[-1]['overkill'],5)

    def test_real_loot_and_inventory_confirmation(self):
        trace=json.loads((Path(__file__).resolve().parents[1]/'results/pure_network/agent_wow_bridge_run24_loot.packets.json').read_text())
        state=replay(trace)
        self.assertEqual(state['status'],'PASS')
        pushes=[e['loot'] for e in state['event_log'] if e.get('opcode')==0x166]
        self.assertEqual((pushes[0]['entry'],pushes[0]['count'],pushes[0]['inventory_count']),(7098,1,1))
        self.assertTrue(any(o['type_id']==1 and o['entry']==7098 for o in state['visible_objects']))
        for p in trace['packets']:
            if p['opcode'] not in (0x160,0x161,0x162,0x166):continue
            raw=base64.b64decode(p['payload_base64'])
            for n in range(len(raw)):
                with self.assertRaises(DecodeError):loot_packet(p['opcode'],raw[:n])

    def test_real_quest_delivery_and_next_autoaccept(self):
        trace=json.loads((Path(__file__).resolve().parents[1]/'results/pure_network/agent_wow_bridge_run31_quest_turnin.packets.json').read_text())
        state=replay(trace)
        self.assertEqual(state['status'],'PASS')
        self.assertEqual([q['quest'] for q in state['self']['quest_log']],[788])
        replies=[e for e in state['event_log'] if e.get('opcode')==0x191]
        payload=base64.b64decode(replies[0]['payload_base64'])
        self.assertEqual(struct.unpack_from('<II',payload),(4641,40))
        for p in trace['packets']:
            if p['opcode']!=0x17d:continue
            raw=base64.b64decode(p['payload_base64'])
            self.assertEqual(quest_packet(0x17d,raw)['quests'][0]['quest'],4641)
            for n in range(len(raw)):
                with self.assertRaises(DecodeError):quest_packet(0x17d,raw[:n])

    def test_real_ghost_reclaim(self):
        root=Path(__file__).resolve().parents[1]/'results/pure_network'
        ghost=replay(json.loads((root/'agent_wow_bridge_run41_release.packets.json').read_text()))
        alive=replay(json.loads((root/'agent_wow_bridge_run42_reclaim.packets.json').read_text()))
        self.assertEqual(ghost['status'],'PASS');self.assertTrue(ghost['self']['ghost'])
        self.assertEqual(ghost['self']['health'],1)
        self.assertFalse(alive['self']['ghost']);self.assertEqual(alive['self']['health'],35)
        self.assertEqual(alive['self']['quest_log'][0]['quest'],788)
        self.assertTrue(any(e.get('kind')=='corpse' and e['corpse']['found'] for e in alive['event_log']))

    def test_real_quest788_first_credit(self):
        trace=json.loads((Path(__file__).resolve().parents[1]/'results/pure_network/agent_wow_bridge_run43_controlled_quest.packets.json').read_text())
        state=replay(trace)
        self.assertEqual(state['status'],'PASS')
        self.assertFalse(state['self']['ghost']);self.assertFalse(state['self']['in_combat'])
        self.assertEqual(state['self']['quest_log'][0]['counters'][0],1)
        credits=[e for e in state['event_log'] if e.get('kind')=='quest_kill']
        self.assertEqual((credits[0]['quest'],credits[0]['entry'],credits[0]['current'],credits[0]['required']),(788,3098,1,8))

    def test_quest788_full_credit_reward_and_relogin(self):
        folder=Path(__file__).resolve().parents[1]/'results/pure_network'
        runs=['run43_controlled_quest','run58_supervised_kill','run59_quest788_controlled','run61_quest788_controlled','run62_quest788_controlled','run64_quest788_controlled','run65_quest788_controlled','run66_quest788_controlled']
        counts=[]
        for run in runs:
            state=replay(json.loads((folder/f'agent_wow_bridge_{run}.packets.json').read_text()))
            self.assertEqual(state['status'],'PASS')
            counts.extend(e['current'] for e in state['event_log'] if e.get('kind')=='quest_kill' and e['quest']==788)
        self.assertEqual(counts,list(range(1,9)))
        reward=replay(json.loads((folder/'agent_wow_bridge_run72_quest788_reward.packets.json').read_text()))
        replies=[e for e in reward['event_log'] if e.get('opcode')==0x191]
        self.assertEqual(struct.unpack_from('<II',base64.b64decode(replies[0]['payload_base64'])),(788,220))
        final=replay(json.loads((folder/'agent_wow_bridge_run73_reward_verify.packets.json').read_text()))
        self.assertEqual(final['status'],'PASS');self.assertEqual(final['self']['quest_log'],[])
        self.assertEqual((final['self']['level'],final['self']['health'],final['self']['max_health']),(2,89,89))
        self.assertFalse(final['self']['ghost']);self.assertFalse(final['self']['in_combat'])

    def test_class_quest_reward_preserves_collection_quest(self):
        folder=Path(__file__).resolve().parents[1]/'results/pure_network'
        state=replay(json.loads((folder/'agent_wow_bridge_run77_trainer_reward.packets.json').read_text()))
        self.assertEqual(state['status'],'PASS')
        self.assertEqual([q['quest'] for q in state['self']['quest_log']],[789])
        rewards=[e for e in state['event_log'] if e.get('opcode')==0x191]
        self.assertEqual(struct.unpack_from('<II',base64.b64decode(rewards[0]['payload_base64'])),(2383,40))

    def test_collection_stack_and_recovery_preserve_items(self):
        folder=Path(__file__).resolve().parents[1]/'results/pure_network'
        for name in ('run79_scorpid_collection','run92_collection_recovery'):
            state=replay(json.loads((folder/f'agent_wow_bridge_{name}.packets.json').read_text()))
            self.assertEqual(state['status'],'PASS')
            tails=sum(o['stack_count'] for o in state['visible_objects'] if o.get('owner_guid')=='9' and o['entry']==4862)
            self.assertEqual(tails,2)
        # Recovery snapshot was intermediate: actual final trace shows re-death.
        self.assertTrue(state['self']['ghost'])
        self.assertEqual(state['self']['health'],1)
        self_events=[e for e in state['event_log'] if e.get('guid')=='9']
        self.assertTrue(any(e.get('fields',{}).get('24')==44 and e.get('fields',{}).get('150')==0 for e in self_events))

    def test_spirit_healer_recovery_and_independent_relogin(self):
        folder=Path(__file__).resolve().parents[1]/'results/pure_network'
        for run in ('run94_spirit_healer','run95_alive_verify'):
            state=replay(json.loads((folder/f'agent_wow_bridge_{run}.packets.json').read_text()))
            self.assertEqual(state['status'],'PASS')
            self.assertFalse(state['self']['ghost']);self.assertFalse(state['self']['in_combat'])
            self.assertEqual((state['self']['health'],state['self']['max_health']),(89,89))
            self.assertEqual(sum(o['stack_count'] for o in state['visible_objects'] if o['entry']==4862 and o.get('owner_guid')=='9'),2)

    def test_incremental_real_pages_equal_full_replay(self):
        folder=Path(__file__).resolve().parents[1]/'results/pure_network'
        for run in ('run23_combat_phases','run78_scorpid_collection','run92_collection_recovery','run95_alive_verify'):
            trace=json.loads((folder/f'agent_wow_bridge_{run}.packets.json').read_text())
            engine=IncrementalWorld(trace['session_id'],trace['self_guid'])
            prefix=[]
            for offset in range(0,len(trace['packets']),17):
                batch=trace['packets'][offset:offset+17];prefix.extend(batch)
                actual=engine.apply(batch)
                expected=replay({**trace,'capture_complete':True,'packets':prefix})
                self.assertEqual(actual,expected)
            self.assertEqual(engine.apply([]),actual)
            with self.assertRaises(DecodeError):engine.apply(trace['packets'][:1])

    def test_incremental_collection_and_relogin_three_tails(self):
        folder=Path(__file__).resolve().parents[1]/'results/pure_network'
        for run in ('run97_scorpid_incremental','run98_collection_verify'):
            trace=json.loads((folder/f'agent_wow_bridge_{run}.packets.json').read_text())
            engine=IncrementalWorld(trace['session_id'],'9')
            for i in range(0,len(trace['packets']),32):state=engine.apply(trace['packets'][i:i+32])
            self.assertEqual(state,replay(trace))
            self.assertEqual(sum(o['stack_count'] for o in state['visible_objects'] if o['entry']==4862 and o.get('owner_guid')=='9'),3)
            self.assertEqual(state['self']['health'],89)
            self.assertFalse(state['self']['ghost']);self.assertFalse(state['self']['in_combat'])


def _pack_guid(guid_int):
    mask = 0
    payload = bytearray()
    for i in range(8):
        byte = (guid_int >> (8 * i)) & 0xFF
        if byte:
            mask |= 1 << i
            payload.append(byte)
    return bytes([mask]) + bytes(payload)


def _pack_update_fields(field_map):
    if not field_map:
        return b"\x00"
    max_idx = max(field_map.keys())
    block_count = (max_idx // 32) + 1
    masks = [0] * block_count
    for idx in field_map:
        masks[idx // 32] |= 1 << (idx % 32)
    out = bytearray([block_count])
    for m in masks:
        out.extend(struct.pack("<I", m))
    for idx in sorted(field_map):
        out.extend(struct.pack("<I", field_map[idx] & 0xFFFFFFFF))
    return bytes(out)


def _pack_go_bytes1(go_state, go_type, art_kit=0, anim_progress=100):
    return (
        (go_state & 0xFF)
        | ((go_type & 0xFF) << 8)
        | ((art_kit & 0xFF) << 16)
        | ((anim_progress & 0xFF) << 24)
    )


def _make_go_create_block(guid_int, xyzo, field_map):
    # UPDATETYPE_CREATE_OBJECT (2), TYPEID_GAMEOBJECT (5), UPDATEFLAG_STATIONARY_POSITION (0x40)
    return (
        b"\x02"
        + _pack_guid(guid_int)
        + bytes([TYPEID_GAMEOBJECT])
        + struct.pack("<H4f", 0x0040, *xyzo)
        + _pack_update_fields(field_map)
    )


def _make_values_block(guid_int, field_map):
    # UPDATETYPE_VALUES (0)
    return b"\x00" + _pack_guid(guid_int) + _pack_update_fields(field_map)


def _wrap_update_packet(seq, blocks):
    raw = struct.pack("<I", len(blocks)) + b"".join(blocks)
    return {
        "sequence": seq,
        "opcode": 0x0A9,
        "payload_base64": base64.b64encode(raw).decode("ascii"),
    }


class GameObjectDoorStateTests(unittest.TestCase):
    """G-08: Dynamic GameObject door/gate decoding and blocking query helpers."""

    def test_decode_gameobject_bytes1_layout(self):
        # Verify byte order matches AzerothCore GameObject.h:203-210:
        # byte0=GOState, byte1=GameobjectTypes, byte2=ArtKit, byte3=AnimProgress
        raw = _pack_go_bytes1(GO_STATE_READY, GAMEOBJECT_TYPE_DOOR, art_kit=3, anim_progress=255)
        decoded = decode_gameobject_bytes1(raw)
        self.assertEqual(decoded["go_state"], GO_STATE_READY)
        self.assertEqual(decoded["go_state_name"], "ready")
        self.assertEqual(decoded["go_type"], GAMEOBJECT_TYPE_DOOR)
        self.assertEqual(decoded["go_art_kit"], 3)
        self.assertEqual(decoded["go_anim_progress"], 255)

    def test_open_closed_alt_non_door_and_delta_updates(self):
        door_closed_guid = 0xF110000100000001
        door_open_guid = 0xF110000100000002
        door_alt_guid = 0xF110000100000003
        trapdoor_guid = 0xF110000100000004
        button_guid = 0xF110000100000005
        chest_guid = 0xF110000100000006
        destroyed_door_guid = 0xF110000100000007
        missing_bytes1_guid = 0xF110000100000008

        create_pkt = _wrap_update_packet(
            1,
            [
                _make_go_create_block(
                    door_closed_guid,
                    (10.0, 0.0, 5.0, 0.0),
                    {
                        3: 1001,
                        GAMEOBJECT_DISPLAYID: 432,
                        GAMEOBJECT_FLAGS: GO_FLAG_LOCKED,
                        GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_READY, GAMEOBJECT_TYPE_DOOR, 0, 100),
                    },
                ),
                _make_go_create_block(
                    door_open_guid,
                    (12.0, 0.0, 5.0, 0.0),
                    {
                        3: 1002,
                        GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_ACTIVE, GAMEOBJECT_TYPE_DOOR, 0, 100),
                    },
                ),
                _make_go_create_block(
                    door_alt_guid,
                    (14.0, 0.0, 5.0, 0.0),
                    {
                        3: 1003,
                        GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_ACTIVE_ALTERNATIVE, GAMEOBJECT_TYPE_DOOR),
                    },
                ),
                _make_go_create_block(
                    trapdoor_guid,
                    (16.0, 0.0, 5.0, 0.0),
                    {
                        3: 1004,
                        GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_READY, GAMEOBJECT_TYPE_TRAPDOOR),
                    },
                ),
                _make_go_create_block(
                    button_guid,
                    (10.0, 1.0, 5.0, 0.0),
                    {
                        3: 2001,
                        GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_READY, GAMEOBJECT_TYPE_BUTTON),
                    },
                ),
                _make_go_create_block(
                    chest_guid,
                    (10.0, -1.0, 5.0, 0.0),
                    {
                        3: 2002,
                        GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_READY, 3),  # GAMEOBJECT_TYPE_CHEST
                    },
                ),
                _make_go_create_block(
                    destroyed_door_guid,
                    (18.0, 0.0, 5.0, 0.0),
                    {
                        3: 1005,
                        GAMEOBJECT_FLAGS: GO_FLAG_DESTROYED,
                        GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_READY, GAMEOBJECT_TYPE_DOOR),
                    },
                ),
                _make_go_create_block(
                    missing_bytes1_guid,
                    (20.0, 0.0, 5.0, 0.0),
                    {3: 2003},
                ),
            ],
        )

        # Delta packet opens the first door (GO_STATE_READY -> GO_STATE_ACTIVE).
        open_delta_pkt = _wrap_update_packet(
            2,
            [
                _make_values_block(
                    door_closed_guid,
                    {GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_ACTIVE, GAMEOBJECT_TYPE_DOOR, 0, 100)},
                )
            ],
        )

        engine = IncrementalWorld("g08_test", "9")
        s1 = engine.apply([create_pkt])
        self.assertEqual(s1["status"], "PASS")
        by_guid = {o["guid"]: o for o in s1["visible_objects"]}

        closed_door = by_guid[str(door_closed_guid)]
        self.assertEqual(closed_door["type_id"], TYPEID_GAMEOBJECT)
        self.assertEqual(closed_door["go_type"], GAMEOBJECT_TYPE_DOOR)
        self.assertEqual(closed_door["go_state"], GO_STATE_READY)
        self.assertEqual(closed_door["go_state_name"], "ready")
        self.assertTrue(closed_door["go_bytes1_transmitted"])
        self.assertTrue(closed_door["go_locked"])
        self.assertTrue(closed_door["is_door"])
        self.assertTrue(closed_door["is_closed_door"])

        open_door = by_guid[str(door_open_guid)]
        self.assertEqual(open_door["go_type"], GAMEOBJECT_TYPE_DOOR)
        self.assertEqual(open_door["go_state"], GO_STATE_ACTIVE)
        self.assertTrue(open_door["is_door"])
        self.assertFalse(open_door["is_closed_door"])

        alt_door = by_guid[str(door_alt_guid)]
        self.assertEqual(alt_door["go_state"], GO_STATE_ACTIVE_ALTERNATIVE)
        self.assertEqual(alt_door["go_state_name"], "active_alternative")
        self.assertTrue(alt_door["is_door"])
        self.assertFalse(alt_door["is_closed_door"])

        trapdoor = by_guid[str(trapdoor_guid)]
        self.assertEqual(trapdoor["go_type"], GAMEOBJECT_TYPE_TRAPDOOR)
        self.assertTrue(trapdoor["is_door"])
        self.assertTrue(trapdoor["is_closed_door"])

        button = by_guid[str(button_guid)]
        self.assertEqual(button["go_type"], GAMEOBJECT_TYPE_BUTTON)
        self.assertEqual(button["go_state"], GO_STATE_READY)
        self.assertFalse(button["is_door"])
        self.assertFalse(button["is_closed_door"])

        chest = by_guid[str(chest_guid)]
        self.assertEqual(chest["go_type"], 3)
        self.assertFalse(chest["is_door"])
        self.assertFalse(chest["is_closed_door"])

        destroyed = by_guid[str(destroyed_door_guid)]
        self.assertTrue(destroyed["is_door"])
        self.assertTrue(destroyed["go_destroyed"])
        self.assertFalse(destroyed["is_closed_door"])

        missing = by_guid[str(missing_bytes1_guid)]
        self.assertFalse(missing["go_bytes1_transmitted"])
        self.assertIsNone(missing["go_type"])
        self.assertIsNone(missing["go_state"])
        self.assertFalse(missing["is_door"])
        self.assertFalse(missing["is_closed_door"])

        # Applying delta flips closed door to open in both IncrementalWorld and full replay.
        s2 = engine.apply([open_delta_pkt])
        s2_full = replay({
            "session_id": "g08_test",
            "self_guid": "9",
            "capture_complete": True,
            "packets": [create_pkt, open_delta_pkt],
        })
        self.assertEqual(s2, s2_full)
        by_guid_2 = {o["guid"]: o for o in s2["visible_objects"]}
        reopened = by_guid_2[str(door_closed_guid)]
        self.assertEqual(reopened["go_state"], GO_STATE_ACTIVE)
        self.assertFalse(reopened["is_closed_door"])

    def test_nearby_closed_doors_and_door_blocks_segment(self):
        door_near = 0xF110000200000001
        door_far = 0xF110000200000002
        door_upper_floor = 0xF110000200000003
        door_open = 0xF110000200000004
        button_on_segment = 0xF110000200000005

        create_pkt = _wrap_update_packet(
            1,
            [
                _make_go_create_block(
                    door_near,
                    (5.0, 0.5, 10.0, 0.0),
                    {3: 3001, GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_READY, GAMEOBJECT_TYPE_DOOR)},
                ),
                _make_go_create_block(
                    door_far,
                    (15.0, -1.0, 10.0, 0.0),
                    {3: 3002, GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_READY, GAMEOBJECT_TYPE_DOOR)},
                ),
                _make_go_create_block(
                    door_upper_floor,
                    (5.0, 0.0, 18.0, 0.0),
                    {3: 3003, GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_READY, GAMEOBJECT_TYPE_DOOR)},
                ),
                _make_go_create_block(
                    door_open,
                    (2.0, 0.0, 10.0, 0.0),
                    {3: 3004, GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_ACTIVE, GAMEOBJECT_TYPE_DOOR)},
                ),
                _make_go_create_block(
                    button_on_segment,
                    (3.0, 0.0, 10.0, 0.0),
                    {3: 3005, GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_READY, GAMEOBJECT_TYPE_BUTTON)},
                ),
            ],
        )

        engine = IncrementalWorld("g08_query", "9")
        world = engine.apply([create_pkt])

        # Radius query excludes open doors, buttons, far doors, and upper-floor doors beyond radius/max_z_delta.
        near = nearby_closed_doors(world, (0.0, 0.0, 10.0), radius=8.0)
        self.assertEqual([d["guid"] for d in near], [str(door_near)])
        self.assertEqual(near[0]["source"], "worldstate_gameobject")
        self.assertAlmostEqual(near[0]["dist_xy"], (5.0**2 + 0.5**2) ** 0.5, places=5)

        # Wide XY radius with max_z_delta excludes the door on the floor 8 yd above.
        near_same_floor = nearby_closed_doors(world, (0.0, 0.0, 10.0), radius=20.0, max_z_delta=3.0)
        self.assertEqual([d["guid"] for d in near_same_floor], [str(door_near), str(door_far)])

        # Segment (0,0,10) -> (20,0,10) intersects both closed doors in order of t, ignores open door/button/upper floor.
        seg = door_blocks_segment(world, (0.0, 0.0, 10.0), (20.0, 0.0, 10.0), clearance_xy=2.0, max_z_delta=3.0)
        self.assertTrue(seg["blocked"])
        self.assertEqual(seg["source"], "worldstate_gameobject")
        self.assertEqual([b["guid"] for b in seg["blockers"]], [str(door_near), str(door_far)])
        self.assertAlmostEqual(seg["blockers"][0]["t"], 0.25, places=5)
        self.assertAlmostEqual(seg["blockers"][0]["dist_xy"], 0.5, places=5)
        self.assertAlmostEqual(seg["blockers"][1]["t"], 0.75, places=5)
        self.assertAlmostEqual(seg["blockers"][1]["dist_xy"], 1.0, places=5)

        # Parallel segment 4 yd off to the side is clear.
        clear_seg = door_blocks_segment(world, (0.0, 4.5, 10.0), (20.0, 4.5, 10.0), clearance_xy=2.0, max_z_delta=3.0)
        self.assertFalse(clear_seg["blocked"])
        self.assertEqual(clear_seg["blockers"], [])

        # Zero-length segment checks point clearance cleanly.
        pt_hit = door_blocks_segment(world, (5.0, 0.0, 10.0), (5.0, 0.0, 10.0), clearance_xy=1.0)
        self.assertTrue(pt_hit["blocked"])
        self.assertEqual(pt_hit["blockers"][0]["guid"], str(door_near))
        pt_miss = door_blocks_segment(world, (0.0, 0.0, 10.0), (0.0, 0.0, 10.0), clearance_xy=1.0)
        self.assertFalse(pt_miss["blocked"])

        # Opening door_near clears the short segment (0,0,10) -> (10,0,10).
        world2 = engine.apply([
            _wrap_update_packet(
                2,
                [_make_values_block(door_near, {GAMEOBJECT_BYTES_1: _pack_go_bytes1(GO_STATE_ACTIVE, GAMEOBJECT_TYPE_DOOR)})],
            )
        ])
        short_after_open = door_blocks_segment(world2, (0.0, 0.0, 10.0), (10.0, 0.0, 10.0), clearance_xy=2.0)
        self.assertFalse(short_after_open["blocked"])
        self.assertEqual(short_after_open["blockers"], [])

    def test_unit_stand_and_sheath_state_decoding_and_standstate_update(self):
        # Verify exact AzerothCore UpdateFields.h & UnitDefines.h indices.
        self.assertEqual(UNIT_FIELD_BYTES_1, 74)
        self.assertEqual(UNIT_FIELD_BYTES_2, 122)
        self.assertEqual((SHEATH_STATE_UNARMED, SHEATH_STATE_MELEE, SHEATH_STATE_RANGED, MAX_SHEATH_STATE), (0, 1, 2, 3))

        self_guid = 10
        # Build player CREATE_OBJECT2 (type_id=4) with UNIT_FIELD_BYTES_1=SIT, UNIT_FIELD_BYTES_2=MELEE | (17<<24)
        fields = {
            UNIT_FIELD_BYTES_1: UNIT_STAND_STATE_SIT,
            UNIT_FIELD_BYTES_2: SHEATH_STATE_MELEE | (17 << 24),
        }
        max_idx = max(fields)
        block_count = (max_idx // 32) + 1
        mask = [0] * block_count
        vals = bytearray()
        for idx in sorted(fields):
            mask[idx // 32] |= 1 << (idx % 32)
            vals.extend(struct.pack("<I", fields[idx]))
        # Create player with living movement block (UPDATEFLAG_LIVING=0x20 | UPDATEFLAG_SELF=0x01)
        guid_packed = bytes([0x01, self_guid])
        living = struct.pack(
            "<IH I 4f I 9f",
            0, 0, 1000,
            100.0, 200.0, 10.0, 0.0,
            0,
            2.5, 7.0, 4.5, 4.722222, 2.5, 7.0, 4.5, 3.141594, 3.141594,
        )
        create_block = (
            b"\x03" + guid_packed + b"\x04" + struct.pack("<H", 0x21) + living
            + bytes([block_count]) + struct.pack(f"<{block_count}I", *mask) + bytes(vals)
        )
        pkt1 = _wrap_update_packet(1, [create_block])

        engine = IncrementalWorld("b02_stance", str(self_guid))
        w1 = engine.apply([pkt1])
        me1 = w1["self"]
        self.assertTrue(me1["bytes1_transmitted"])
        self.assertEqual(me1["stand_state"], UNIT_STAND_STATE_SIT)
        self.assertEqual(me1["stand_state_name"], "sit")
        self.assertTrue(me1["bytes2_transmitted"])
        self.assertEqual(me1["sheath_state"], SHEATH_STATE_MELEE)
        self.assertEqual(me1["sheath_state_name"], "melee")

        # SMSG_STANDSTATE_UPDATE (0x29D) 1-byte direct update transitions stand_state to KNEEL.
        pkt2 = {
            "sequence": 2,
            "monotonic_ms": 200,
            "opcode": 0x29D,
            "payload_base64": base64.b64encode(bytes([UNIT_STAND_STATE_KNEEL])).decode("ascii"),
        }
        w2 = engine.apply([pkt2])
        self.assertEqual(w2["self"]["stand_state"], UNIT_STAND_STATE_KNEEL)
        self.assertEqual(w2["self"]["stand_state_name"], "kneel")
        self.assertEqual(w2["event_log"][-1]["kind"], "stand_state_update")
        self.assertEqual(w2["event_log"][-1]["stand_state"], UNIT_STAND_STATE_KNEEL)

        # Subsequent UPDATE_OBJECT with UNIT_FIELD_BYTES_1=STAND and UNIT_FIELD_BYTES_2=RANGED supersedes override.
        pkt3 = _wrap_update_packet(
            3,
            [
                _make_values_block(
                    self_guid,
                    {
                        UNIT_FIELD_BYTES_1: UNIT_STAND_STATE_STAND,
                        UNIT_FIELD_BYTES_2: SHEATH_STATE_RANGED,
                    },
                )
            ],
        )
        w3 = engine.apply([pkt3])
        self.assertEqual(w3["self"]["stand_state"], UNIT_STAND_STATE_STAND)
        self.assertEqual(w3["self"]["stand_state_name"], "stand")
        self.assertEqual(w3["self"]["sheath_state"], SHEATH_STATE_RANGED)
        self.assertEqual(w3["self"]["sheath_state_name"], "ranged")

        # Truncated/oversized 0x29D is rejected cleanly without corrupting state.
        pkt4_bad = {
            "sequence": 4,
            "monotonic_ms": 300,
            "opcode": 0x29D,
            "payload_base64": base64.b64encode(b"\x01\x02").decode("ascii"),
        }
        w4 = engine.apply([pkt4_bad])
        self.assertTrue(w4["errors"])
        self.assertEqual(w4["self"]["stand_state"], UNIT_STAND_STATE_STAND)


if __name__ == "__main__":
    unittest.main()
