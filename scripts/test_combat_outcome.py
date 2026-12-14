import unittest
import json
from pathlib import Path

from agent_wow_combat_outcome import CombatOutcome, preparation_evidence


def state(cursor=12, hp=57, guid='a', events=None):
    return dict(session_id='s', packets=cursor, errors=[],
                transport_poll={'caught_up': True},
                self={'guid': '9', 'health': 175, 'ghost': False},
                visible_objects=[dict(guid=guid, health=hp, health_transmitted=True)],
                event_log=events or [])


def zero(seq=12, guid='a'):
    return dict(sequence=seq, guid=guid, fields={'24': 0}, kind=0)


class TerminalTests(unittest.TestCase):
    def test_dead_beats_old_exit(self):
        r = CombatOutcome('s', 'a', 10).observe(state(hp=0, events=[zero()]), request_exit=True)
        self.assertEqual(r.terminal, 'dead')
        self.assertFalse(r.recovery_required)

    def test_near_zero_is_alive(self):
        self.assertEqual(CombatOutcome('s', 'a', 10).observe(state(hp=1)).terminal, 'alive')

    def test_missing_xp_alone_unknown(self):
        s = state(); s['visible_objects'] = []; s['self']['xp'] = 999
        self.assertEqual(CombatOutcome('s', 'a', 10).observe(s).terminal, 'unknown')

    def test_two_guids(self):
        r = CombatOutcome('s', 'a', 10).observe(state(events=[zero(guid='b')]))
        self.assertEqual(r.terminal, 'alive')

    def test_creation_zero_not_dead(self):
        s = state(hp=0); s['visible_objects'][0]['health_transmitted'] = False
        self.assertEqual(CombatOutcome('s', 'a', 10).observe(s).terminal, 'unknown')

    def test_stop_is_not_dead(self):
        s = state(events=[dict(sequence=12, kind='attack_stop', attack={
            'attacker_guid': '9', 'target_guid': 'a', 'target_dead': False})])
        self.assertEqual(CombatOutcome('s', 'a', 10).observe(s).terminal, 'alive')

    def test_authoritative_death(self):
        s = state(events=[dict(sequence=12, kind='attack_stop', attack={
            'attacker_guid': '9', 'target_guid': 'a', 'target_dead': True})])
        self.assertEqual(CombatOutcome('s', 'a', 10).observe(s).terminal, 'dead')

    def test_second_attacker_still_recovers(self):
        s = state(hp=0, events=[zero(), dict(sequence=11, kind='attack_start',
            attack={'attacker_guid': 'b', 'target_guid': '9'})])
        r = CombatOutcome('s', 'a', 10).observe(s)
        self.assertEqual(r.terminal, 'dead'); self.assertIn('extra_attacker', r.reasons)

    def test_actual100_unchanged(self):
        s = state(hp=0, events=[zero()]); s['self']['health'] = 97
        self.assertIn('actual100', CombatOutcome('s', 'a', 10).observe(s).reasons)

    def test_sequence_session_and_baseline(self):
        c = CombatOutcome('s', 'a', 10)
        self.assertEqual(c.observe(state(events=[zero(9)])).terminal, 'alive')
        with self.assertRaises(ValueError): c.observe(state(cursor=11))
        s = state(); s['session_id'] = 'other'
        with self.assertRaises(ValueError): c.observe(s)

    def test_sticky_and_single_count(self):
        c = CombatOutcome('s', 'a', 10)
        self.assertTrue(c.observe(state(hp=0, events=[zero()])).new_kill)
        self.assertFalse(c.observe(state(hp=0, events=[zero()])).new_kill)
        s = state(cursor=13); s['visible_objects'] = []
        self.assertEqual(c.observe(s).terminal, 'dead')

    def test_uncaught_zero_not_proof(self):
        s = state(hp=0, events=[zero()]); s['transport_poll']['caught_up'] = False
        self.assertEqual(CombatOutcome('s', 'a', 10).observe(s).terminal, 'unknown')

    def test_callback_snapshot_is_detached(self):
        s = state(events=[zero()]); calls = []
        def callback(): calls.append(1); return s
        r = CombatOutcome('s', 'a', 10).from_callback(callback)
        s['event_log'].clear()
        self.assertEqual(len(calls), 1); self.assertEqual(r.terminal, 'dead')


class PreparationTests(unittest.TestCase):
    def result(self, rows, **kw):
        return preparation_evidence(rows, caster='9', target='a', baseline=10, cursor=20, **kw)

    def go(self, **kw):
        return dict(sequence=11, spell=1715, caster='9', cast_count=1, **kw)

    def aura(self):
        return dict(sequence=12, target='a', auras=[dict(spell=1715, caster='9')])

    def test_hit_not_aura(self):
        r = self.result([self.go(hits=['a'])])
        self.assertEqual(r['outcome'], 'hit'); self.assertFalse(r['aura_observed'])

    def test_miss_does_not_disprove_late_aura(self):
        r = self.result([self.go(misses=[dict(target='a', outcome='miss')]), self.aura()])
        self.assertTrue(r['explicit_failure']); self.assertTrue(r['aura_observed'])

    def test_unknown_not_explicit_fail(self):
        self.assertEqual(self.result([])['outcome'], 'unknown')
        self.assertFalse(self.result([])['explicit_failure'])

    def test_caster_target_count_and_cursor(self):
        rows = [self.go(hits=['b']), dict(self.go(hits=['a']), caster='8'),
                dict(self.go(hits=['a']), cast_count=2),
                dict(self.go(hits=['a']), sequence=21),
                dict(self.aura(), target='b')]
        self.assertEqual(self.result(rows)['outcome'], 'unknown')
        self.assertFalse(self.result(rows)['aura_observed'])


class FixedCaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from agent_wow_worldstate import IncrementalWorld
        root = Path(__file__).resolve().parents[1]
        fixture = root / '.cache/efficiency_prepared18_analysis.json'
        if not fixture.exists():
            raise unittest.SkipTest('local private fixed capture not present')
        cls.units = json.loads(fixture.read_bytes())['units']
        t = json.loads((root / 'results/pure_network/agent_wow_bridge_level18_preparedfight_20261120_r1.packets.json').read_bytes())
        cls.session = t['session_id']
        world = IncrementalWorld(t['session_id'], t['self_guid'])
        cls.states = {}; previous = 0
        for cursor in sorted({u['end_cursor'] for u in cls.units} | {9187, 9188, 9191}):
            s = world.apply([p for p in t['packets'] if previous < p['sequence'] <= cursor])
            s['transport_poll'] = {'caught_up': True}
            cls.states[cursor] = json.loads(json.dumps(s))
            previous = cursor

    def test_unit18_9187_9188_and_no_duplicate(self):
        u = self.units[17]; c = CombatOutcome(self.session, u['selected']['guid'], u['cursor'])
        self.assertEqual(c.observe(self.states[9187], request_exit=True).terminal, 'alive')
        r = c.observe(self.states[9188], request_exit=True)
        self.assertEqual(r.terminal, 'dead'); self.assertTrue(r.new_kill)
        self.assertFalse(c.observe(self.states[9191], request_exit=True).new_kill)

    def test_all_22_encounters_reconcile(self):
        kills = exits = 0
        for u in self.units:
            c = CombatOutcome(self.session, u['selected']['guid'], u['cursor'])
            r = c.observe(self.states[u['end_cursor']])
            kills += r.new_kill; exits += r.terminal != 'dead'
            self.assertFalse(c.observe(self.states[u['end_cursor']]).new_kill)
        self.assertEqual((kills, exits), (16, 6))

    def test_real_15_preparations(self):
        outcomes = []; auras = 0
        for u in self.units:
            for attempt in u['preparation']:
                r = preparation_evidence(u['spells']+u['aura'], caster='9',
                    target=u['selected']['guid'], baseline=attempt['baseline'], cursor=u['end_cursor'])
                outcomes.append(r['outcome']); auras += r['aura_observed']
        self.assertEqual([outcomes.count(x) for x in ('hit', 'miss', 'dodge', 'block')], [9,4,1,1])
        self.assertEqual(auras, 9)


if __name__ == '__main__':
    unittest.main()
