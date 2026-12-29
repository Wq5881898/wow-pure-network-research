import base64
import json
import struct
import sys
import types
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import agent_wow_rectangle_worker as worker
from agent_wow_combat_outcome import CombatOutcome
from agent_wow_worldstate import IncrementalWorld
from warrior_combat import (
    BATTLE_STANCE,
    BLOOD_FURY,
    BLOODRAGE,
    EXECUTE,
    FORM_BATTLE_STANCE,
    HAMSTRING,
    OVERPOWER,
    VICTORIOUS_AURA,
    VICTORY_RUSH,
    WarriorCombat,
    commit_to_kill_allowed,
    decode_initial_spells,
    decode_talents_info,
    post_kill_low_hp_safe,
    should_override_low_hp_stop,
)


def pack_guid(guid_int):
    mask = 0
    raw = bytearray()
    for i in range(8):
        b = (guid_int >> (8 * i)) & 0xFF
        if b:
            mask |= 1 << i
            raw.append(b)
    return bytes([mask]) + bytes(raw)


def aura_update_payload(target_guid_int, slot, spell, *, caster_guid_int=9, duration_ms=15000):
    data = bytearray(pack_guid(target_guid_int))
    data.append(slot)
    data.extend(struct.pack('<I', spell))
    if spell:
        flags = 0x20  # has duration, has caster (bit 0x08 clear)
        data.extend(bytes([flags, 18, 0]))
        data.extend(pack_guid(caster_guid_int))
        data.extend(struct.pack('<II', duration_ms, duration_ms))
    return base64.b64encode(bytes(data)).decode()


def spell_go_payload(caster_int, spell, target_int=None, cast_count=1):
    data = bytearray(pack_guid(caster_int) + pack_guid(caster_int))
    data.extend(struct.pack('<BIII', cast_count, spell, 0, 1000))
    if target_int is not None:
        data.append(1)
        data.extend(struct.pack('<Q', target_int))
    else:
        data.append(0)
    data.append(0)  # 0 misses
    return base64.b64encode(bytes(data)).decode()


class FakeClock:
    def __init__(self, start=100.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class FakeBackend:
    def __init__(self):
        self.calls = []

    def rpc(self, method, params):
        self.calls.append((method, params))
        return {'result': {}}


class CommitToKillTests(unittest.TestCase):
    def _state(self, self_hp, target_hp, target_max=356, *, in_combat=True, attackers=('mob1',), caught_up=True, errors=None):
        events = [
            {'sequence': i + 1, 'kind': 'attack_start', 'attack': {'attacker_guid': g, 'target_guid': '9'}}
            for i, g in enumerate(attackers)
        ]
        return {
            'session_id': 's1',
            'packets': 50,
            'errors': list(errors or []),
            'transport_poll': {'caught_up': caught_up},
            'self': {'guid': '9', 'level': 18, 'health': self_hp, 'max_health': 418, 'in_combat': in_combat, 'ghost': False},
            'visible_objects': [
                {'guid': 'mob1', 'health': target_hp, 'max_health': target_max, 'health_transmitted': True,
                 'movement': {'position_xyzo': [712.0, -2595.0, 93.0, 0.0]}},
            ],
            'event_log': events,
        }

    def test_execute_range_and_hp_advantage_override_low_hp_stop(self):
        # Exact r9 scenario: self 84 HP vs mob 34/356 HP -> MUST commit to kill!
        s = self._state(84, 34, 356)
        proof = CombatOutcome('s1', 'mob1', 10).observe(s)
        self.assertEqual(proof.reasons, ('actual100',))
        ok, detail = should_override_low_hp_stop(s, s['visible_objects'][0], proof, 100)
        self.assertTrue(ok)
        self.assertEqual(detail['reason'], 'execute_range_and_hp_advantage')

        # Even if self HP drops below target HP while target is in execute range (25 vs 34): trade/finish!
        s2 = self._state(25, 34, 356)
        proof2 = CombatOutcome('s1', 'mob1', 10).observe(s2)
        ok2, detail2 = should_override_low_hp_stop(s2, s2['visible_objects'][0], proof2, 100)
        self.assertTrue(ok2)
        self.assertEqual(detail2['reason'], 'execute_range')

        # Target HP < self HP even above execute_hp and above 25% ratio (95 self vs 90 mob of 340 max): commit!
        s3 = self._state(95, 90, 340)
        proof3 = CombatOutcome('s1', 'mob1', 10).observe(s3)
        ok3, detail3 = should_override_low_hp_stop(s3, s3['visible_objects'][0], proof3, 100)
        self.assertTrue(ok3)
        self.assertEqual(detail3['reason'], 'target_hp_below_self')

        # Target healthy (220/356) and self low (84): MUST retreat!
        s4 = self._state(84, 220, 356)
        proof4 = CombatOutcome('s1', 'mob1', 10).observe(s4)
        ok4, detail4 = should_override_low_hp_stop(s4, s4['visible_objects'][0], proof4, 100)
        self.assertFalse(ok4)
        self.assertEqual(detail4['reason'], 'retreat_required')

    def test_never_overrides_extra_attacker_or_dead_or_opaque_recovery(self):
        # Extra attacker present while mob1 is at 20 HP -> MUST NOT override!
        s = self._state(84, 20, 356, attackers=('mob1', 'mob2'))
        proof = CombatOutcome('s1', 'mob1', 10).observe(s)
        self.assertIn('extra_attacker', proof.reasons)
        ok, detail = should_override_low_hp_stop(s, s['visible_objects'][0], proof, 100)
        self.assertFalse(ok)
        self.assertEqual(detail['reason'], 'non_hp_recovery_required')

        # Opaque recovery_required without reasons attribute -> MUST NOT override!
        opaque = types.SimpleNamespace(terminal='alive', recovery_required=True)
        ok_op, _ = should_override_low_hp_stop(self._state(84, 20, 356), {'guid': 'mob1', 'health': 20, 'max_health': 356}, opaque, 100)
        self.assertFalse(ok_op)

        # Self dead -> MUST NOT override!
        s_dead = self._state(0, 20, 356)
        ok_dead, _ = commit_to_kill_allowed(s_dead, s_dead['visible_objects'][0], 100)
        self.assertFalse(ok_dead)

    def test_post_kill_low_hp_safe(self):
        dead_ev = {'sequence': 12, 'guid': 'mob1', 'kind': 0, 'fields': {'24': 0}}
        s = self._state(60, 0, 356, in_combat=False, attackers=())
        s['event_log'] = [dead_ev]
        term = CombatOutcome('s1', 'mob1', 10).observe(s)
        self.assertEqual(term.terminal, 'dead')
        self.assertEqual(term.reasons, ('actual100',))
        self.assertTrue(post_kill_low_hp_safe(s, term))

        # With second attacker still active -> NOT safe to stay!
        s2 = self._state(60, 0, 356, in_combat=True, attackers=('mob2',))
        s2['event_log'].append(dead_ev)
        term2 = CombatOutcome('s1', 'mob1', 10).observe(s2)
        self.assertFalse(post_kill_low_hp_safe(s2, term2))

    def test_r9_real_packet_replay_commits_instead_of_retreating_at_84hp_vs_34hp(self):
        trace_path = ROOT / 'results/pure_network/agent_wow_bridge_level19_ne_dynamic_patrol_20261124_r9.packets.json'
        if not trace_path.is_file():
            self.skipTest('r9 packet trace not present')
        trace = json.loads(trace_path.read_text(encoding='utf-8'))
        iw = IncrementalWorld(trace['session_id'], '9')
        target_guid = '17379391016515321304'
        state_2065 = None
        for pkt in trace['packets']:
            st = iw.apply([pkt])
            if pkt['sequence'] == 2065:
                state_2065 = st
                break
        self.assertIsNotNone(state_2065)
        state_2065['transport_poll'] = {'caught_up': True}
        me = state_2065['self']
        tgt = next(o for o in state_2065['visible_objects'] if o['guid'] == target_guid)
        self.assertEqual(me['health'], 84)
        self.assertEqual(tgt['health'], 34)

        original = (worker.RUN, worker.PLAN)
        self.addCleanup(worker.configure, *original)
        worker.configure('fixture', ROOT / 'data/stages/18_19_barrens_ne.json')
        proof = CombatOutcome(trace['session_id'], target_guid, 1950).observe(state_2065)
        self.assertTrue(proof.recovery_required)
        self.assertEqual(proof.reasons, ('actual100',))
        commits = []
        stopped, ret = worker.evaluate_refresh_guard(
            state_2065, target_guid, proof,
            trace['packets'][2064]['monotonic_ms'],
            1000.0, 500.0, 100, True, lambda s, g: True, 2065,
            on_commit=commits.append,
        )
        self.assertIsNone(stopped)
        self.assertIsNone(ret)
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0]['self_hp'], 84)
        self.assertEqual(commits[0]['target_hp'], 34)
        self.assertEqual(commits[0]['reason'], 'execute_range_and_hp_advantage')


class WarriorCombatRotationTests(unittest.TestCase):
    def _state(self, *, rage=300, self_hp=380, tgt_hp=350, in_combat=True, events=None, tgt_guid='1001'):
        return {
            'self': {
                'guid': '9', 'level': 18, 'health': self_hp, 'max_health': 418,
                'in_combat': in_combat, 'ghost': False, 'powers': [0, rage, 0, 0, 0, 0, 0],
            },
            'visible_objects': [
                {'guid': tgt_guid, 'type_id': 3, 'health': tgt_hp, 'max_health': 356,
                 'movement': {'position_xyzo': [712.0, -2595.0, 93.0, 0.0]}},
            ],
            'event_log': list(events or []),
            'transport_poll': {'caught_up': True},
            'errors': [],
        }

    def test_decode_initial_spells_and_talents_info(self):
        # Synthetic SMSG_INITIAL_SPELLS
        raw = struct.pack('<BH', 0, 3) + struct.pack('<IH', 78, 0) + struct.pack('<IH', 5242, 0) + struct.pack('<IH', 34428, 0)
        self.assertEqual(decode_initial_spells(raw), {78, 5242, 34428})

        # Synthetic SMSG_TALENTS_INFO (0 free pts, 1 spec, active=0, 3 talents, 6 glyphs)
        t_raw = bytearray(struct.pack('<BIBB', 0, 0, 1, 0))
        t_raw.append(3)
        for tid, rk in ((157, 4), (124, 2), (127, 0)):
            t_raw.extend(struct.pack('<IB', tid, rk))
        t_raw.append(6)
        t_raw.extend(struct.pack('<6H', 0, 0, 0, 0, 0, 0))
        info = decode_talents_info(bytes(t_raw))
        self.assertFalse(info['pet'])
        self.assertEqual(info['free_points'], 0)
        self.assertEqual(info['specs'][0]['talents'], {157: 4, 124: 2, 127: 0})

    def test_rotation_priority_victory_rush_shout_rend_hs_blood_fury(self):
        clock = FakeClock(100.0)
        b = FakeBackend()
        learned = {78, 284, 772, 6546, 6673, 5242, VICTORY_RUSH, BLOOD_FURY, HAMSTRING, 12664}
        rot = WarriorCombat(b, clock=clock, learned_spells=learned)
        self.assertEqual(rot.heroic_strike_cost(), 120)  # 3/3 Imp HS

        # Tick 1: Victorious aura active (0x496 SMSG_AURA_UPDATE) -> Blood Fury (off-GCD) + Victory Rush (0 rage GCD) + HS (off-GCD, rage 300 >= 120+100)
        evs = [
            {'sequence': 1, 'guid': '9', 'fields': {'122': 17 << 24}},
            {'sequence': 2, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 0, VICTORIOUS_AURA, duration_ms=18000)},
        ]
        st = self._state(rage=300, tgt_hp=350, events=evs)
        rot.tick_combat(st, st['visible_objects'][0], 2.5)
        spells_sent = [p['spell'] for _, p in b.calls]
        self.assertEqual(spells_sent, [BLOOD_FURY, VICTORY_RUSH, 284])
        self.assertEqual(b.calls[0][1]['targetGuid'], '0')
        self.assertEqual(b.calls[1][1]['targetGuid'], '1001')
        self.assertEqual(b.calls[2][1]['targetGuid'], '1001')

        # Server confirms Blood Fury GO, Victorious removed, and outgoing melee swing clears hs_queued
        clock.advance(1.6)
        b.calls.clear()
        evs.extend([
            {'sequence': 3, 'opcode': 0x132, 'payload_base64': spell_go_payload(9, BLOOD_FURY)},
            {'sequence': 4, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 0, 0)},
            {'sequence': 5, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'victim_state': 1}},
        ])
        # Tick 2: Blood Fury on CD, Victorious gone -> Battle Shout Rank 2 (5242) + Heroic Strike R2 (284)
        st2 = self._state(rage=350, tgt_hp=280, events=evs)
        rot.tick_combat(st2, st2['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [5242, 284])

        # Server confirms Battle Shout aura on self and outgoing swing
        clock.advance(2.1)
        b.calls.clear()
        evs.extend([
            {'sequence': 6, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 1, 5242, duration_ms=120000)},
            {'sequence': 7, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'victim_state': 1}},
        ])
        # Tick 3: BS up -> Rend Rank 2 (6546) + HS R2 (284)
        st3 = self._state(rage=250, tgt_hp=200, events=evs)
        rot.tick_combat(st3, st3['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [6546, 284])

        # Server confirms Rend aura on target -> next tick skips Rend, skips HS while queued, skips Rend when target HP < 150
        clock.advance(2.1)
        b.calls.clear()
        evs.extend([
            {'sequence': 8, 'opcode': 0x496, 'payload_base64': aura_update_payload(1001, 0, 6546, caster_guid_int=9, duration_ms=15000)},
            {'sequence': 9, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'victim_state': 1}},
        ])
        # Tick 4: rage 130 (>= 120 Imp HS, BS & Rend both up -> reserve=0) -> ONLY HS R2!
        st4 = self._state(rage=130, tgt_hp=90, events=evs)
        rot.tick_combat(st4, st4['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [284])

    def test_overpower_on_enemy_dodge_and_retreat_hamstring(self):
        clock = FakeClock(200.0)
        b = FakeBackend()
        rot = WarriorCombat(b, clock=clock, learned_spells={OVERPOWER, HAMSTRING, 5242}, use_heroic_strike=False)
        evs = [
            {'sequence': 1, 'guid': '9', 'fields': {'122': 17 << 24}},
            {'sequence': 2, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 1, 5242, duration_ms=120000)},
            {'sequence': 3, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'victim_state': 2}},
            {'sequence': 4, 'kind': 'attack_start', 'attack': {'attacker_guid': '1001', 'target_guid': '9'}},
        ]
        st = self._state(rage=150, tgt_hp=200, events=evs)
        rot.tick_combat(st, st['visible_objects'][0], 2.0)
        self.assertEqual([p['spell'] for _, p in b.calls], [OVERPOWER])

        # Retreat Hamstring fires once on in-melee attacker when rage >= 100
        b.calls.clear()
        rec = rot.cast_retreat_hamstring(st, [710.0, -2595.0, 93.0], lambda o, t: (o['movement']['position_xyzo'][:3], 'fix'), 1000)
        self.assertIsNotNone(rec)
        self.assertEqual(rec['spell'], HAMSTRING)
        self.assertEqual(b.calls[0][1]['targetGuid'], '1001')
        # Immediate second call within 3s is suppressed (no spam)
        rec2 = rot.cast_retreat_hamstring(st, [710.0, -2595.0, 93.0], lambda o, t: (o['movement']['position_xyzo'][:3], 'fix'), 1000)
        self.assertIsNone(rec2)

    def test_aura_update_0x496_preserves_other_slots_and_0x495_replaces_all(self):
        clock = FakeClock(300.0)
        b = FakeBackend()
        rot = WarriorCombat(b, clock=clock, learned_spells={6673, VICTORY_RUSH, 284, 12664})
        evs = [
            # Shared-sequence UPDATE_OBJECT packet (seq=5) with another object BEFORE self guid '9'
            {'sequence': 5, 'guid': '7777', 'fields': {'122': 0}},
            {'sequence': 5, 'guid': '9', 'fields': {'122': 17 << 24}},
            # SMSG_AURA_UPDATE_ALL (0x495): Battle Stance in slot 0
            {'sequence': 6, 'opcode': 0x495, 'payload_base64': aura_update_payload(9, 0, 2457, duration_ms=0)},
            # SMSG_AURA_UPDATE (0x496): Battle Shout in slot 3
            {'sequence': 7, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 3, 6673, duration_ms=120000)},
            # SMSG_AURA_UPDATE (0x496): Victorious in slot 2 must NOT wipe Battle Shout in slot 3
            {'sequence': 8, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 2, VICTORIOUS_AURA, duration_ms=20000)},
            # SMSG_AURA_UPDATE (0x496): unrelated aura in slot 1 added then removed must NOT wipe slots 2 or 3
            {'sequence': 9, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 1, 5302, duration_ms=5000)},
            {'sequence': 10, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 1, 0)},
        ]
        st = self._state(rage=150, tgt_hp=300, events=evs)
        rot.update(st)
        self.assertEqual(rot.shapeshift, 17)
        self.assertTrue(rot.has_battle_shout(300.0))
        self.assertTrue(rot.has_victorious(300.0))

        # SMSG_AURA_UPDATE_ALL (0x495) DOES replace the whole aura table
        evs.append({'sequence': 11, 'opcode': 0x495, 'payload_base64': aura_update_payload(9, 0, 2457, duration_ms=0)})
        rot.update(self._state(rage=150, tgt_hp=300, events=evs))
        self.assertFalse(rot.has_battle_shout(300.0))
        self.assertFalse(rot.has_victorious(300.0))

    def test_pending_rage_blocks_stale_hs_and_overkill_blocks_victory_rush_on_dead_mob(self):
        clock = FakeClock(400.0)
        b = FakeBackend()
        rot = WarriorCombat(b, clock=clock, learned_spells={6673, 6546, 284, 12664, VICTORY_RUSH})
        evs = [
            {'sequence': 1, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 3, 6673, duration_ms=120000)},
        ]
        # Rage is 180 -> casts Rend (100 rage), leaves 80 < 120 so HS is NOT queued
        st = self._state(rage=180, tgt_hp=300, events=evs)
        rot.tick_combat(st, st['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [6546])

        # 0.2s later, server hasn't sent rage decrement yet (powers[1] still 180) -> MUST NOT queue HS!
        clock.advance(0.2)
        b.calls.clear()
        rot.tick_combat(self._state(rage=180, tgt_hp=300, events=evs), st['visible_objects'][0], 2.5)
        self.assertEqual(b.calls, [])

        # Server confirms GO + rage drop + killing blow overkill + Victorious aura while target health field is still stale >0
        clock.advance(0.2)
        evs.extend([
            {'sequence': 2, 'opcode': 0x132, 'payload_base64': spell_go_payload(9, 6546, target_int=1001)},
            {'sequence': 3, 'guid': '9', 'fields': {'26': 160}},
            {'sequence': 4, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'full_damage': 60, 'overkill': 19, 'victim_state': 1}},
            {'sequence': 5, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 2, VICTORIOUS_AURA, duration_ms=20000)},
        ])
        st_dying = self._state(rage=160, tgt_hp=41, events=evs)
        rot.tick_combat(st_dying, st_dying['visible_objects'][0], 2.5)
        self.assertEqual(b.calls, [])  # Do NOT fire Victory Rush on dead mob 1001!
        self.assertTrue(rot.has_victorious(clock()))

        # Next living mob 1002 immediately gets Victory Rush!
        clock.advance(2.0)
        st_next = self._state(rage=0, tgt_hp=300, events=evs, tgt_guid='1002')
        rot.tick_combat(st_next, st_next['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [VICTORY_RUSH])

    def test_r10_real_packet_replay_retains_shapeshift_battle_shout_and_victorious(self):
        trace_path = ROOT / 'results/pure_network/agent_wow_bridge_level19_ne_warrior_combat_20261125_r10.packets.json'
        if not trace_path.is_file():
            self.skipTest('r10 packet trace not present')
        trace = json.loads(trace_path.read_text(encoding='utf-8'))
        iw = IncrementalWorld(trace['session_id'], '9')
        clock = FakeClock(0.0)
        rot = WarriorCombat(FakeBackend(), clock=clock)
        checked_seq549 = False
        for pkt in trace['packets']:
            clock.t = pkt['monotonic_ms'] / 1000.0
            st = iw.apply([pkt])
            rot.update(st)
            if pkt['sequence'] == 549:
                # In r10, seq=533 applied Victorious (slot 2), seq=545 applied Battle Shout (slot 3),
                # and seq=549 removed unrelated spell 5302 (slot 1). Both BS and Victorious MUST remain active!
                self.assertEqual(rot.shapeshift, 17)
                self.assertTrue(rot.has_battle_shout(clock.t))
                self.assertTrue(rot.has_victorious(clock.t))
                checked_seq549 = True
                break
        self.assertTrue(checked_seq549)

    def test_retreat_hamstring_matches_stale_pos_via_recent_melee_and_faces(self):
        clock = FakeClock(500.0)
        b = FakeBackend()
        rot = WarriorCombat(b, clock=clock, learned_spells={HAMSTRING})
        # Mob cached 27.3yd away (exact s2 3256 stale-position failure), yet just hit us in melee.
        evs = [
            {'sequence': 1, 'guid': '9', 'fields': {'122': 17 << 24}},
            {'sequence': 2, 'kind': 'attack_start', 'attack': {'attacker_guid': '7249', 'target_guid': '9'}},
            {'sequence': 3, 'kind': 'attacker_state', 'attack': {'attacker_guid': '7249', 'target_guid': '9', 'full_damage': 23}},
        ]
        st = {
            'self': {'guid': '9', 'health': 132, 'max_health': 459, 'ghost': False, 'in_combat': True, 'powers': [0, 120]},
            'visible_objects': [{
                'guid': '7249', 'type_id': 3, 'entry': 3256, 'level': 17, 'health': 386, 'max_health': 386,
                'movement': {'position_xyzo': [595.5, -1787.7, 92.9, 0.0]},
            }],
            'event_log': evs,
        }
        faced = []
        rot.update(st)
        self.assertTrue(rot.has_unsnared_attacker(st))
        rec = rot.cast_retreat_hamstring(
            st, [629.8, -1790.5, 92.1],
            lambda o, t: (o['movement']['position_xyzo'][:3], 'stale'), 1000,
            face_fn=lambda ang: faced.append(round(ang, 3)),
            fallback_face_angle=2.8,
        )
        self.assertIsNotNone(rec)
        self.assertEqual(rec['spell'], HAMSTRING)
        self.assertEqual(rec['matched_via'], 'recent_melee')
        self.assertTrue(rec['faced'])
        self.assertEqual(faced, [2.8])
        self.assertEqual(b.calls[0][1]['targetGuid'], '7249')

        # Once Hamstring aura lands, has_unsnared_attacker becomes False.
        evs.append({'sequence': 4, 'opcode': 0x496, 'payload_base64': aura_update_payload(7249, 0, HAMSTRING, duration_ms=15000)})
        rot.update(st)
        self.assertFalse(rot.has_unsnared_attacker(st))

    def test_multi_attacker_early_abort_and_raised_floor_and_no_commit(self):
        orig_p = dict(worker.P)
        try:
            worker.P.update({'bounds': [500, 800, -2100, -1700], 'start_level': 20, 'stop_level': 21, 'progression': True})
            ev2 = [
                {'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': '7885', 'target_guid': '9'}},
                {'sequence': 2, 'kind': 'attack_start', 'attack': {'attacker_guid': '7249', 'target_guid': '9'}},
            ]
            def mk_state(self_hp, tgt_hp, tgt_lv=17, add_lv=17, events=ev2):
                return {
                    'self': {'guid': '9', 'level': 20, 'health': self_hp, 'max_health': 459, 'ghost': False, 'in_combat': True},
                    'visible_objects': [
                        {'guid': '7885', 'type_id': 3, 'entry': 3245, 'level': tgt_lv, 'health': tgt_hp, 'max_health': 386,
                         'health_transmitted': True, 'movement': {'position_xyzo': [620.0, -1780.0, 92.0, 0.0]}},
                        {'guid': '7249', 'type_id': 3, 'entry': 3256, 'level': add_lv, 'health': 386, 'max_health': 386,
                         'health_transmitted': True, 'movement': {'position_xyzo': [618.0, -1782.0, 92.0, 0.0]}},
                    ],
                    'event_log': events,
                    'transport_poll': {'caught_up': True},
                }
            proof = SimpleNamespace(terminal='alive', recovery_required=False, reasons=())
            # 1) 2 ordinary fightable mobs (lv17+lv17 vs lv20 at 436/459 HP) -> stand and fight, do NOT early-abort!
            st_2v1_ok = mk_state(436, 322, 17, 17)
            stopped_2v1, _ = worker.evaluate_refresh_guard(
                st_2v1_ok, '7885', proof, 1000, 9999.0, 10.0, 100, True, lambda s, g: True, 10,
            )
            self.assertIsNone(stopped_2v1)

            # 1b) Default max_defend_level_delta=2 stands against +2 ordinary add, early-aborts on +3 or elite;
            # configuring max_defend_level_delta=1 early-aborts on +2 as well.
            st_plus2 = mk_state(436, 322, 17, 22)
            stopped_plus2, _ = worker.evaluate_refresh_guard(
                st_plus2, '7885', proof, 1000, 9999.0, 10.0, 100, True, lambda s, g: True, 10,
            )
            self.assertIsNone(stopped_plus2)
            st_over = mk_state(436, 322, 17, 23)
            stopped_over, _ = worker.evaluate_refresh_guard(
                st_over, '7885', proof, 1000, 9999.0, 10.0, 100, True, lambda s, g: True, 10,
            )
            self.assertIsNotNone(stopped_over)
            self.assertEqual(stopped_over[0], 'refresh_multi_attacker_retreat')
            worker.P['max_defend_level_delta'] = 1
            stopped_over_cfg1, _ = worker.evaluate_refresh_guard(
                st_plus2, '7885', proof, 1000, 9999.0, 10.0, 100, True, lambda s, g: True, 10,
            )
            self.assertIsNotNone(stopped_over_cfg1)
            self.assertEqual(stopped_over_cfg1[0], 'refresh_multi_attacker_retreat')
            worker.P.pop('max_defend_level_delta', None)

            # 2) 2 ordinary mobs keep normal low floor (NOT raised to 35%=161): at 150/459 (>100) keep fighting;
            # below base floor (90/459 <= 100) with primary healthy (200/386 > 90) -> retreat!
            st_1v2_mid = mk_state(150, 200, 17, 17)
            stopped_mid, _ = worker.evaluate_refresh_guard(
                st_1v2_mid, '7885', proof, 1000, 9999.0, 10.0, 100, True, lambda s, g: True, 12,
            )
            self.assertIsNone(stopped_mid)
            st_floor_retreat = mk_state(90, 200, 17, 17)
            stopped_fl, _ = worker.evaluate_refresh_guard(
                st_floor_retreat, '7885', proof, 1000, 9999.0, 10.0, 100, True, lambda s, g: True, 12,
            )
            self.assertIsNotNone(stopped_fl)
            self.assertEqual(stopped_fl[0], 'refresh_low_health')
            self.assertTrue(stopped_fl[1]['multi_attackers'])

            # 3) 2 ordinary mobs at low HP with primary IN EXECUTE RANGE (40/386) or target_hp < self_hp -> finish kill!
            st_floor_exec = mk_state(150, 40, 17, 17)
            stopped_exec, _ = worker.evaluate_refresh_guard(
                st_floor_exec, '7885', proof, 1000, 9999.0, 10.0, 100, True, lambda s, g: True, 12,
            )
            self.assertIsNone(stopped_exec)
            allowed_commit, commit_det = commit_to_kill_allowed(st_floor_exec, st_floor_exec['visible_objects'][0], 100)
            self.assertTrue(allowed_commit)
            self.assertEqual(commit_det['reason'], 'multi_attacker_execute_finish')

            # 3b) 3 attackers raise floor to 35% (161/459) and NEVER commit to kill even in execute range
            ev3 = ev2 + [{'sequence': 3, 'kind': 'attack_start', 'attack': {'attacker_guid': '9999', 'target_guid': '9'}}]
            st_3v1 = mk_state(150, 40, 17, 17, events=ev3)
            eff_3v1, multi_3v1 = worker.effective_combat_floor(st_3v1, 100, self_guid='9')
            self.assertTrue(multi_3v1)
            self.assertEqual(eff_3v1, 161)
            allowed_3v1, _ = commit_to_kill_allowed(st_3v1, st_3v1['visible_objects'][0], 100)
            self.assertFalse(allowed_3v1)

            # 4) Single-target 1v1 at 150/459 HP keeps normal 100 HP floor (zero regression).
            ev1 = [{'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': '7885', 'target_guid': '9'}}]
            st_1v1 = mk_state(150, 200, 17, 17, events=ev1)
            stopped_1v1, _ = worker.evaluate_refresh_guard(
                st_1v1, '7885', proof, 1000, 9999.0, 10.0, 100, True, lambda s, g: True, 13,
            )
            self.assertIsNone(stopped_1v1)
        finally:
            worker.P.clear(); worker.P.update(orig_p)

    def test_s2_real_packet_replay_aborts_2v1_at_436hp_and_hamstrings_stale_raptor(self):
        trace_path = ROOT / 'results/pure_network/agent_wow_bridge_level21_nw_chain_20261127_s2.packets.json'
        if not trace_path.is_file():
            self.skipTest('s2 packet trace not present')
        trace = json.loads(trace_path.read_text(encoding='utf-8'))
        iw = IncrementalWorld(trace['session_id'], '9')
        clock = FakeClock(0.0)
        b = FakeBackend()
        rot = WarriorCombat(b, clock=clock)
        orig_p = dict(worker.P)
        try:
            worker.P.update({'bounds': [480, 740, -2100, -1720], 'start_level': 20, 'stop_level': 21, 'progression': True})
            checked_2v1 = False
            checked_ham = False
            proof = SimpleNamespace(terminal='alive', recovery_required=False, reasons=())
            for pkt in trace['packets']:
                clock.t = pkt['monotonic_ms'] / 1000.0
                st = iw.apply([pkt])
                rot.update(st)
                if pkt['sequence'] == 4177:
                    # Exact moment lv17 3256 joins lv17 3245: player at 436 HP stands and fights 2 ordinary lower-level mobs!
                    st_caught = dict(st, transport_poll={'caught_up': True})
                    stopped, _ = worker.evaluate_refresh_guard(
                        st_caught, '17379391016465047885', proof, pkt['monotonic_ms'], 9999999.0, clock.t, 100, True, lambda s, g: True, 4177,
                    )
                    self.assertIsNone(stopped)
                    self.assertGreaterEqual(st['self']['health'], 400)
                    checked_2v1 = True
                if pkt['sequence'] == 4284:
                    # Mid-retreat after 3256 hit player (stale pos 27.3yd away): force rage=120 to simulate post-hit rage
                    st_sim = dict(st, self=dict(st['self'], powers=[0, 120]))
                    self.assertTrue(rot.needs_hamstring_chunk(
                        st_sim, [629.8, -1790.5, 92.1],
                        lambda o, t: ((o.get('movement') or {}).get('position_xyzo', [0, 0, 0])[:3], 'raw'),
                        pkt['monotonic_ms'],
                    ))
                    faced = []
                    rec = rot.cast_retreat_hamstring(
                        st_sim, [629.8, -1790.5, 92.1],
                        lambda o, t: ((o.get('movement') or {}).get('position_xyzo', [0, 0, 0])[:3], 'raw'),
                        pkt['monotonic_ms'],
                        face_fn=lambda a: faced.append(a),
                        fallback_face_angle=2.2,
                    )
                    self.assertIsNotNone(rec)
                    self.assertEqual(rec['spell'], HAMSTRING)
                    self.assertEqual(rec['matched_via'], 'recent_melee')
                    self.assertEqual(b.calls[-1][1]['targetGuid'], '17379391016649597249')
                    self.assertEqual(len(faced), 1)
                    checked_ham = True
                    break
            self.assertTrue(checked_2v1 and checked_ham)
        finally:
            worker.P.clear(); worker.P.update(orig_p)

    def test_needs_hamstring_chunk_distinguishes_melee_vs_ranged_and_low_rage(self):
        clock = FakeClock(600.0)
        b = FakeBackend()
        rot = WarriorCombat(b, clock=clock, learned_spells={HAMSTRING})
        # Packed guid helper for 0x131 SMSG_SPELL_START: caster=2002 casting 5401 Lizard Bolt (2000ms)
        def pack_guid(val):
            mask = 0; out = bytearray()
            for i in range(8):
                byte = (val >> (8 * i)) & 0xFF
                if byte:
                    mask |= (1 << i); out.append(byte)
            return bytes([mask]) + bytes(out)

        g2002 = pack_guid(2002)
        spell_start_5401 = base64.b64encode(g2002 + g2002 + struct.pack('<BIII', 0, 5401, 0, 2000)).decode()
        evs = [
            {'sequence': 1, 'guid': '9', 'fields': {'122': 17 << 24}},
            {'sequence': 2, 'kind': 'attack_start', 'attack': {'attacker_guid': '2002', 'target_guid': '9'}},
            {'sequence': 3, 'kind': 'attacker_state', 'attack': {'attacker_guid': '2002', 'target_guid': '9', 'full_damage': 24}},
        ]
        st = {
            'self': {'guid': '9', 'health': 350, 'max_health': 486, 'ghost': False, 'in_combat': True, 'powers': [0, 120]},
            'visible_objects': [{
                'guid': '2002', 'type_id': 3, 'entry': 3239, 'level': 21, 'health': 500, 'max_health': 500,
                'movement': {'position_xyzo': [-2515.0, -1930.0, 92.0, 0.0]},
            }],
            'event_log': evs,
        }
        rot.update(st)
        est = lambda o, t: (o['movement']['position_xyzo'][:3], 'raw')
        # 1) Just hit in melee + 120 rage -> needs 14yd hamstring chunk
        self.assertTrue(rot.needs_hamstring_chunk(st, [-2515.0, -1948.0, 92.0], est, 1000))
        # 2) Low rage (<100) -> full 30yd sprint, do NOT crawl at 14yd!
        st_low = dict(st, self=dict(st['self'], powers=[0, 40]))
        self.assertFalse(rot.needs_hamstring_chunk(st_low, [-2515.0, -1948.0, 92.0], est, 1000))
        # 3) Mob switches to casting 5401 Lizard Bolt at 18yd away -> full 30yd sprint!
        clock.advance(0.7)
        evs.append({'sequence': 4, 'opcode': 0x131, 'payload_base64': spell_start_5401})
        rot.update(st)
        self.assertFalse(rot.needs_hamstring_chunk(st, [-2515.0, -1948.0, 92.0], est, 1700))
        # And cast_retreat_hamstring does NOT waste a turnaround on that distant ranged caster
        self.assertIsNone(rot.cast_retreat_hamstring(st, [-2515.0, -1948.0, 92.0], est, 1700, fallback_face_angle=1.5))

    def test_taurajo_s1_real_packet_replay_releases_14yd_lock_on_ranged_thunderhead(self):
        trace_path = ROOT / 'results/pure_network/agent_wow_bridge_level22_taurajo_chain_20261127_s1.packets.json'
        if not trace_path.is_file():
            self.skipTest('taurajo s1 packet trace not present')
        trace = json.loads(trace_path.read_text(encoding='utf-8'))
        iw = IncrementalWorld(trace['session_id'], '9')
        clock = FakeClock(0.0)
        rot = WarriorCombat(FakeBackend(), clock=clock)
        checked_ranged_sprint = False
        est = lambda o, t: ((o.get('movement') or {}).get('position_xyzo', [0, 0, 0])[:3], 'raw')
        for pkt in trace['packets']:
            clock.t = pkt['monotonic_ms'] / 1000.0
            st = iw.apply([pkt])
            rot.update(st)
            if pkt['sequence'] == 460:
                # By seq 460: 1243 has Hamstring aura, 1244 is casting 5401 Lizard Bolt from ~20yd away.
                # Old has_unsnared_attacker() returned True (locking 14yd chunks all the way to anchor).
                # New needs_hamstring_chunk() MUST return False -> full 30yd sprint!
                self.assertTrue(rot.has_unsnared_attacker(st))
                st_rage = dict(st, self=dict(st['self'], powers=[0, 150]))
                self.assertFalse(rot.needs_hamstring_chunk(st_rage, [-2515.0, -1940.0, 92.0], est, pkt['monotonic_ms']))
                checked_ranged_sprint = True
                break
        self.assertTrue(checked_ranged_sprint)

    def test_lv27_high_ranks_bloodrage_execute_and_no_charge(self):
        clock = FakeClock(700.0)
        b = FakeBackend()
        # Full lv27 learned kit including Charge R1/R2 (100/6178), which MUST NOT be dispatched.
        learned = {
            78, 284, 285, 1608, 772, 6546, 6547, 6673, 5242, 6192,
            VICTORY_RUSH, OVERPOWER, EXECUTE, BLOODRAGE, BLOOD_FURY,
            HAMSTRING, 100, 6178, 12664,
        }
        rot = WarriorCombat(b, clock=clock, learned_spells=learned)
        evs = [{'sequence': 1, 'guid': '9', 'fields': {'122': 17 << 24}}]

        # 1) Low rage opener on healthy pull -> Blood Fury + Bloodrage (both off-GCD), NO Charge!
        st = self._state(rage=40, self_hp=400, tgt_hp=350, events=evs)
        rot.tick_combat(st, st['visible_objects'][0], 3.0)
        self.assertEqual([p['spell'] for _, p in b.calls], [BLOOD_FURY, BLOODRAGE])
        self.assertEqual(b.calls[1][1]['targetGuid'], '0')

        # Confirm GO puts both on CD; next tick with high rage picks highest ranks: BS R3 (6192) + HS R4 (1608)
        clock.advance(2.0)
        b.calls.clear()
        evs.extend([
            {'sequence': 2, 'opcode': 0x132, 'payload_base64': spell_go_payload(9, BLOOD_FURY)},
            {'sequence': 3, 'opcode': 0x132, 'payload_base64': spell_go_payload(9, BLOODRAGE)},
        ])
        st2 = self._state(rage=350, self_hp=380, tgt_hp=340, events=evs)
        rot.tick_combat(st2, st2['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [6192, 1608])

        # With BS R3 aura active and outgoing swing -> Rend R3 (6547) + HS R4 (1608)
        clock.advance(2.0)
        b.calls.clear()
        evs.extend([
            {'sequence': 4, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 1, 6192, duration_ms=120000)},
            {'sequence': 5, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'victim_state': 1}},
        ])
        st3 = self._state(rage=260, self_hp=380, tgt_hp=300, events=evs)
        rot.tick_combat(st3, st3['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [6547, 1608])

        # 2) Execute strict <20% gate (max_health=500 => 100 is exactly 20% -> NOT Execute; 99 -> Execute!)
        clock.advance(2.0)
        b.calls.clear()
        evs.extend([
            {'sequence': 6, 'opcode': 0x496, 'payload_base64': aura_update_payload(1001, 0, 6547, caster_guid_int=9, duration_ms=15000)},
            {'sequence': 7, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'victim_state': 1}},
        ])
        st_at20 = self._state(rage=200, self_hp=380, tgt_hp=100, events=evs)
        st_at20['visible_objects'][0]['max_health'] = 500
        rot.tick_combat(st_at20, st_at20['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [1608])  # Not Execute at exact 20%

        clock.advance(2.0)
        b.calls.clear()
        evs.append({'sequence': 8, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'victim_state': 1}})
        st_below20 = self._state(rage=220, self_hp=380, tgt_hp=99, events=evs)
        st_below20['visible_objects'][0]['max_health'] = 500
        rot.tick_combat(st_below20, st_below20['visible_objects'][0], 2.5)
        # Execute spends up to 300 rage (all 220 here), so HS is NOT double-queued!
        self.assertEqual([p['spell'] for _, p in b.calls], [EXECUTE])
        self.assertEqual(b.calls[0][1]['targetGuid'], '1001')

        # 3) Tiny dying mob (<35 HP) skips Execute; low self HP (<70%) skips Bloodrage even after 60s CD
        clock.advance(65.0)
        b.calls.clear()
        st_low = self._state(rage=160, self_hp=250, tgt_hp=25, events=evs)
        st_low['visible_objects'][0]['max_health'] = 500
        rot.tick_combat(st_low, st_low['visible_objects'][0], 2.5)
        self.assertNotIn(EXECUTE, [p['spell'] for _, p in b.calls])
        self.assertNotIn(BLOODRAGE, [p['spell'] for _, p in b.calls])
        self.assertNotIn(100, [p['spell'] for _, p in b.calls])
        self.assertNotIn(6178, [p['spell'] for _, p in b.calls])

    def test_lv30_to_40_spell_ranks_and_taste_for_blood(self):
        clock = FakeClock(400.0)
        b = FakeBackend()
        learned = {6192, 11549, 1608, 11564, 6547, 6548, 5308, 20658, 7384, 12294, 12664}
        rot = WarriorCombat(b, clock=clock, learned_spells=learned)
        # Taste for Blood aura (60503) + Battle Shout R4 already active -> Overpower fires on GCD, HS R5 queues off-GCD
        evs = [
            {'sequence': 1, 'guid': '9', 'fields': {'122': 17 << 24}},
            {'sequence': 2, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 0, 11549, duration_ms=120000)},
            {'sequence': 3, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 1, 60503, duration_ms=9000)},
        ]
        st = self._state(rage=350, self_hp=380, tgt_hp=450, events=evs)
        st['visible_objects'][0]['max_health'] = 500
        rot.tick_combat(st, st['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [7384, 11564])

        # Next GCD after TfB consumed: Rend R4 (6548) applies
        clock.advance(2.0)
        b.calls.clear()
        evs.extend([
            {'sequence': 4, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 1, 0)},
            {'sequence': 5, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'victim_state': 1}},
        ])
        st2 = self._state(rage=350, self_hp=380, tgt_hp=400, events=evs)
        st2['visible_objects'][0]['max_health'] = 500
        rot.tick_combat(st2, st2['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [6548, 11564])

        # With Rend R4 up and >=300 rage -> Mortal Strike (12294)
        clock.advance(2.0)
        b.calls.clear()
        evs.extend([
            {'sequence': 6, 'opcode': 0x496, 'payload_base64': aura_update_payload(1001, 0, 6548, caster_guid_int=9, duration_ms=15000)},
            {'sequence': 7, 'kind': 'attacker_state', 'attack': {'attacker_guid': '9', 'target_guid': '1001', 'victim_state': 1}},
        ])
        st3 = self._state(rage=320, self_hp=380, tgt_hp=350, events=evs)
        st3['visible_objects'][0]['max_health'] = 500
        rot.tick_combat(st3, st3['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [12294])

        # Below 20% HP -> Execute Rank 2 (20658)
        clock.advance(2.0)
        b.calls.clear()
        st4 = self._state(rage=200, self_hp=380, tgt_hp=80, events=evs)
        st4['visible_objects'][0]['max_health'] = 500
        rot.tick_combat(st4, st4['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [20658])

    def test_ensure_battle_stance_reapplies_when_missing_and_skips_when_active(self):
        clock = FakeClock(500.0)
        b = FakeBackend()
        rot = WarriorCombat(b, clock=clock, learned_spells={BATTLE_STANCE, 6548, 11549})

        # 1) shapeshift is None (e.g. after server crash/restart) -> dispatches 2457
        st_none = self._state(rage=0, self_hp=1800, tgt_hp=500, in_combat=False, events=[])
        rec1 = rot.ensure_battle_stance(st_none)
        self.assertIsNotNone(rec1)
        self.assertEqual(rec1['spell'], BATTLE_STANCE)
        self.assertEqual(rec1['target_guid'], '0')
        self.assertEqual(rec1['reason'], 'ensure_battle_stance')
        self.assertEqual([p['spell'] for _, p in b.calls], [BATTLE_STANCE])

        # 2) Within 2.0s cooldown -> suppressed (no spam)
        clock.advance(1.5)
        b.calls.clear()
        self.assertIsNone(rot.ensure_battle_stance(st_none))
        self.assertEqual(b.calls, [])

        # 3) After >=2.0s with shapeshift still 0 in tick_combat -> auto-reapplies 2457 and holds melee casts
        clock.advance(0.6)
        evs = [{'sequence': 1, 'guid': '9', 'fields': {'122': 0}}]
        st_zero = self._state(rage=200, self_hp=1800, tgt_hp=500, in_combat=True, events=evs)
        dispatched = rot.tick_combat(st_zero, st_zero['visible_objects'][0], 2.5)
        self.assertEqual([r['spell'] for r in dispatched], [BATTLE_STANCE])
        self.assertEqual([p['spell'] for _, p in b.calls], [BATTLE_STANCE])

        # 4) Once server reports shapeshift == 17 (FORM_BATTLE_STANCE) -> never re-dispatches 2457
        clock.advance(5.0)
        b.calls.clear()
        evs.append({'sequence': 2, 'guid': '9', 'fields': {'122': FORM_BATTLE_STANCE << 24}})
        st_active = self._state(rage=200, self_hp=1800, tgt_hp=500, in_combat=False, events=evs)
        self.assertIsNone(rot.ensure_battle_stance(st_active))
        self.assertEqual(rot.shapeshift, FORM_BATTLE_STANCE)
        self.assertEqual(b.calls, [])

    def test_heroic_strike_overpower_rage_gate_dedup_and_cc_backoff(self):
        clock = FakeClock(800.0)
        b = FakeBackend()
        learned = {BATTLE_STANCE, 11549, 11564, 6548, OVERPOWER, 12664}  # hs_cost = 120
        rot = WarriorCombat(b, clock=clock, learned_spells=learned)
        evs = [
            {'sequence': 1, 'guid': '9', 'fields': {'122': FORM_BATTLE_STANCE << 24}},
            {'sequence': 2, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 0, 11549, duration_ms=120000)},
            {'sequence': 3, 'opcode': 0x496, 'payload_base64': aura_update_payload(1001, 0, 6548, caster_guid_int=9, duration_ms=15000)},
        ]
        # 1) Queue HS at 140 rage (no Overpower proc yet)
        st1 = self._state(rage=140, self_hp=1800, tgt_hp=900, events=evs)
        rot.tick_combat(st1, st1['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [11564])
        self.assertTrue(rot.hs_queued)

        # 2) Taste for Blood procs while HS is queued and rage=150 (< 50 + 120):
        #    Overpower MUST wait instead of starving queued HS into SPELL_FAILED_NO_POWER (85).
        clock.advance(0.4)
        b.calls.clear()
        evs.append({'sequence': 4, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 1, 60503, duration_ms=9000)})
        st2 = self._state(rage=150, self_hp=1800, tgt_hp=850, events=evs)
        rot.tick_combat(st2, st2['visible_objects'][0], 2.5)
        self.assertEqual(b.calls, [])

        #    Once rage >= 170 (50 + 120), Overpower fires cleanly without starving HS!
        clock.advance(0.2)
        st3 = self._state(rage=180, self_hp=1800, tgt_hp=850, events=evs)
        rot.tick_combat(st3, st3['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [OVERPOWER])

        # 3) Paired 0x130 (SMSG_CAST_FAILED) + 0x133 (SMSG_SPELL_FAILURE) for same (spell, cast_count)
        #    counts ONCE in cast_failed instead of double-counting!
        clock.advance(0.3)
        b.calls.clear()
        fail_130 = base64.b64encode(struct.pack('<BIB', 14, 11564, 85)).decode('ascii')
        fail_133 = base64.b64encode(bytes([0x01, 9]) + struct.pack('<BIB', 14, 11564, 0)).decode('ascii')
        evs.extend([
            {'sequence': 5, 'opcode': 0x130, 'payload_base64': fail_130},
            {'sequence': 6, 'opcode': 0x133, 'payload_base64': fail_133},
        ])
        rot.update(self._state(rage=100, self_hp=1800, tgt_hp=800, events=evs))
        self.assertEqual(rot.stats['cast_failed'].get('11564'), 1)
        self.assertFalse(rot.hs_queued)

        # 4) 0x130 reason=108 (CC/stun) backs off HS for 1.0s so we don't spam 4x during stun
        clock.advance(2.0)
        b.calls.clear()
        evs.append({'sequence': 7, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 1, 0)})  # clear TfB
        fail_108 = base64.b64encode(struct.pack('<BIB', 20, 11564, 108)).decode('ascii')
        evs.append({'sequence': 8, 'opcode': 0x130, 'payload_base64': fail_108})
        st4 = self._state(rage=250, self_hp=1800, tgt_hp=800, events=evs)
        rot.tick_combat(st4, st4['visible_objects'][0], 2.5)
        self.assertEqual(b.calls, [])
        self.assertEqual(rot.stats['cast_failed'].get('11564'), 2)

        #    After 1.05s backoff expires, HS resumes normally
        clock.advance(1.05)
        rot.tick_combat(st4, st4['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [11564])

    def test_offensive_hamstring_on_low_hp_humanoid_and_screamer_preserves_execute_priority(self):
        clock = FakeClock(900.0)
        b = FakeBackend()
        learned = {11549, 11565, 11572, 20660, 12294, OVERPOWER, HAMSTRING, 12664}
        rot = WarriorCombat(
            b,
            clock=clock,
            learned_spells=learned,
            creature_types={6190: 7, 6193: 7, 8759: 1},
        )
        evs = [
            {'sequence': 1, 'guid': '9', 'fields': {'122': 17 << 24}},
            {'sequence': 2, 'opcode': 0x496, 'payload_base64': aura_update_payload(9, 0, 11549, duration_ms=120000)},
            {'sequence': 3, 'opcode': 0x496, 'payload_base64': aura_update_payload(1001, 0, 11572, caster_guid_int=9, duration_ms=15000)},
        ]

        # 1) 6193 Spitelash Screamer at 24% HP (480/2000), unsnared, 180 rage -> fires Hamstring (1715), reserves against HS
        st1 = self._state(rage=180, self_hp=2000, tgt_hp=480, events=evs)
        st1['visible_objects'][0].update({'entry': 6193, 'max_health': 2000})
        dispatched = rot.tick_combat(st1, st1['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [HAMSTRING])
        self.assertEqual(dispatched[0]['reason'], 'offensive_hamstring')
        self.assertEqual(rot.stats['offensive_hamstrings'], 1)

        # 2) Once Hamstring aura lands on 6193 -> does NOT recast Hamstring
        clock.advance(4.0)
        b.calls.clear()
        evs.append({'sequence': 4, 'opcode': 0x496, 'payload_base64': aura_update_payload(1001, 1, HAMSTRING, caster_guid_int=9, duration_ms=15000)})
        st2 = self._state(rage=180, self_hp=2000, tgt_hp=420, events=evs)
        st2['visible_objects'][0].update({'entry': 6193, 'max_health': 2000})
        rot.tick_combat(st2, st2['visible_objects'][0], 2.5)
        self.assertNotIn(HAMSTRING, [p['spell'] for _, p in b.calls])
        self.assertEqual([p['spell'] for _, p in b.calls], [11565])

        # 3) Below 20% HP (360/2000) on unsnared 6193 with rage >= 150 -> Execute ALWAYS beats offensive Hamstring!
        clock.advance(4.0)
        b.calls.clear()
        st3 = self._state(rage=200, self_hp=2000, tgt_hp=360, events=evs, tgt_guid='1002')
        st3['visible_objects'][0].update({'entry': 6193, 'max_health': 2000})
        rot.tick_combat(st3, st3['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [20660])

        # 4) Below 20% HP on unsnared 6193 with rage=120 (<150 for Execute) -> offensive Hamstring snares before flee!
        clock.advance(2.0)
        b.calls.clear()
        st4 = self._state(rage=120, self_hp=2000, tgt_hp=340, events=evs, tgt_guid='1003')
        st4['visible_objects'][0].update({'entry': 6193, 'max_health': 2000})
        rot.tick_combat(st4, st4['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [HAMSTRING])
        self.assertEqual(rot.stats['offensive_hamstrings'], 2)

        # 5) Beast (type=1, entry=8759) at 24% HP does NOT waste rage on offensive Hamstring
        clock.advance(4.0)
        b.calls.clear()
        st5 = self._state(rage=180, self_hp=2000, tgt_hp=480, events=evs, tgt_guid='1004')
        st5['visible_objects'][0].update({'entry': 8759, 'max_health': 2000})
        evs.append({'sequence': 5, 'opcode': 0x496, 'payload_base64': aura_update_payload(1004, 0, 11572, caster_guid_int=9, duration_ms=15000)})
        rot.tick_combat(st5, st5['visible_objects'][0], 2.5)
        self.assertNotIn(HAMSTRING, [p['spell'] for _, p in b.calls])

        # 6) Updated Lv46 default ratio (0.32): 6193 at 30% HP (600/2000) fires Hamstring BEFORE flee threshold
        from warrior_combat import DEFAULT_OFFENSIVE_HAMSTRING_RATIO
        self.assertAlmostEqual(DEFAULT_OFFENSIVE_HAMSTRING_RATIO, 0.32, places=3)
        clock.advance(4.0)
        b.calls.clear()
        st6 = self._state(rage=180, self_hp=2000, tgt_hp=600, events=evs, tgt_guid='1005')
        st6['visible_objects'][0].update({'entry': 6193, 'max_health': 2000})
        evs.append({'sequence': 6, 'opcode': 0x496, 'payload_base64': aura_update_payload(1005, 0, 11572, caster_guid_int=9, duration_ms=15000)})
        dispatched6 = rot.tick_combat(st6, st6['visible_objects'][0], 2.5)
        self.assertEqual([p['spell'] for _, p in b.calls], [HAMSTRING])
        self.assertEqual(dispatched6[0]['reason'], 'offensive_hamstring')

    def test_stand_and_fight_slowed_pops_all_learned_cooldowns_and_never_casts_unlearned(self):
        from warrior_combat import (
            BLOOD_FURY, BLOODRAGE, CLEAVE_RANKS, DEMORALIZING_SHOUT_RANKS,
            RETALIATION, SWEEPING_STRIKES, THUNDER_CLAP_RANKS, WHIRLWIND,
        )
        clock = FakeClock(500.0)
        b = FakeBackend()
        # Ora's actual Lv 43 learned spells from DB character_spell + SMSG_INITIAL_SPELLS
        learned = {
            2457, 2687, 7384, 8205, 11549, 11554, 11565, 11572, 11608,
            12328, 12664, 1680, 20230, 20572, 20660, 34428,
        }
        rot = WarriorCombat(b, clock=clock, learned_spells=learned, self_guid='14')
        rot.shapeshift = 17  # Battle Stance
        rot.retaliation_ready_at = 0.0

        def multi_state(rage=400, self_hp=900, max_hp=2131, seq=1):
            return {
                'self': {
                    'guid': '14', 'health': self_hp, 'max_health': max_hp,
                    'in_combat': True, 'ghost': False, 'powers': [0, rage],
                    'run_speed': 4.2,
                },
                'transport_poll': {'caught_up': True},
                'errors': [],
                'visible_objects': [
                    {'guid': 'm1', 'type_id': 3, 'entry': 5426, 'level': 44, 'rank': 0, 'health': 2100, 'max_health': 2100, 'in_combat': True, 'target_guid': '14'},
                    {'guid': 'm2', 'type_id': 3, 'entry': 5426, 'level': 44, 'rank': 0, 'health': 2100, 'max_health': 2100, 'in_combat': True, 'target_guid': '14'},
                    {'guid': 'm3', 'type_id': 3, 'entry': 5423, 'level': 43, 'rank': 0, 'health': 2000, 'max_health': 2000, 'in_combat': True, 'target_guid': '14'},
                ],
                'event_log': [
                    {'sequence': 1, 'kind': 'attack_start', 'attack': {'attacker_guid': 'm1', 'target_guid': '14'}},
                    {'sequence': 2, 'kind': 'attack_start', 'attack': {'attacker_guid': 'm2', 'target_guid': '14'}},
                    {'sequence': 3, 'kind': 'attack_start', 'attack': {'attacker_guid': 'm3', 'target_guid': '14'}},
                ],
            }

        # Tick 1: Off-GCD Blood Fury (20572) + Bloodrage (2687, even at <70% HP!) + GCD Retaliation (20230)
        st = multi_state(rage=250, self_hp=900)
        d1 = rot.tick_combat(st, st['visible_objects'][0], 2.5, stand_and_fight=True)
        spells1 = [r['spell'] for r in d1]
        self.assertIn(BLOOD_FURY, spells1)
        self.assertIn(BLOODRAGE, spells1)
        self.assertIn(RETALIATION, spells1)
        self.assertNotIn(WHIRLWIND, spells1)  # Battle Stance never casts Whirlwind
        # Simulate SMSG_SPELL_GO cooldown confirmation for Blood Fury & Bloodrage
        rot.blood_fury_cd_until = clock() + 120.0
        rot.bloodrage_cd_until = clock() + 60.0

        # Tick 2 (after GCD): Sweeping Strikes (12328)
        clock.advance(2.0)
        b.calls.clear()
        st2 = multi_state(rage=450, self_hp=850)
        d2 = rot.tick_combat(st2, st2['visible_objects'][0], 2.5, stand_and_fight=True)
        self.assertEqual([r['spell'] for r in d2], [SWEEPING_STRIKES])

        # Tick 3 (after GCD): Demoralizing Shout Rank 3 (11554)
        clock.advance(2.0)
        b.calls.clear()
        st3 = multi_state(rage=400, self_hp=800)
        d3 = rot.tick_combat(st3, st3['visible_objects'][0], 2.5, stand_and_fight=True)
        self.assertEqual([r['spell'] for r in d3], [11554])
        self.assertIn(11554, DEMORALIZING_SHOUT_RANKS)
        # Simulate server applying 30s Demoralizing Shout debuff on m1
        rot.auras['m1'] = {0: {'spell': 11554, 'caster': '14', 'expires': clock() + 30.0}}

        # Tick 4 (after GCD + 12s post-Retaliation): Thunder Clap Rank 4 (8205) + Cleave queued on subsequent swing
        clock.advance(12.5)
        b.calls.clear()
        st4 = multi_state(rage=400, self_hp=750)
        d4 = rot.tick_combat(st4, st4['visible_objects'][0], 2.5, stand_and_fight=True)
        self.assertEqual([r['spell'] for r in d4], [8205])
        self.assertIn(8205, THUNDER_CLAP_RANKS)

        # Tick 5 (during GCD, after pending_rage_spend settles): Cleave Rank 3 (11608) queued off-GCD instead of Heroic Strike
        clock.advance(0.9)
        b.calls.clear()
        st5 = multi_state(rage=400, self_hp=700)
        d5 = rot.tick_combat(st5, st5['visible_objects'][0], 2.5, stand_and_fight=True)
        self.assertEqual([r['spell'] for r in d5], [11608])
        self.assertIn(11608, CLEAVE_RANKS)

        # Berserker Stance (19) with Whirlwind (1680) learned casts Whirlwind in multi stand-and-fight
        rot_z = WarriorCombat(b, clock=clock, learned_spells={1680, 11608}, self_guid='14')
        rot_z.shapeshift = 19
        b.calls.clear()
        dz = rot_z.tick_combat(multi_state(rage=350, self_hp=900), multi_state()['visible_objects'][0], 2.5, stand_and_fight=True)
        self.assertIn(WHIRLWIND, [r['spell'] for r in dz])

        # Unlearned skills must NEVER be cast even in stand_and_fight mode
        rot_min = WarriorCombat(b, clock=clock, learned_spells={2457, 11565}, self_guid='14')
        rot_min.shapeshift = 17
        b.calls.clear()
        dmin = rot_min.tick_combat(multi_state(rage=500, self_hp=800), multi_state()['visible_objects'][0], 2.5, stand_and_fight=True)
        for r in dmin:
            self.assertIn(r['spell'], rot_min.learned_spells)


if __name__ == '__main__':
    unittest.main()
