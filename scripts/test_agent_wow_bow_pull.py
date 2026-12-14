import base64
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_wow_bow_pull import bow_assist_blockers, bow_combat_seconds, choose_pull_route, melee_entry_blockers, settled_bow_gap, shot_evidence


class BowPullTests(unittest.TestCase):
    def test_bow_step_only_for_fresh_settled_chase_just_outside_melee(self):
        here = (0, 0, 0)
        motion = {'path_kind': 'linear', 'source_sequence': 31,
                  'received_monotonic_ms': 1000, 'duration_ms': 1500,
                  'path_xyz': [(20, 0, 0), (5.49988, 0, 0)]}
        self.assertEqual(settled_bow_gap(here, motion, shot_cursor=30, now_ms=2600),
                         (5.49988, 0, 0))
        for changes, cursor, clock in (
            ({}, 31, 2600),                       # predates this shot
            ({}, 30, 2400),                       # still approaching
            ({}, 30, 3501),                       # no longer fresh
            ({'stopped': True}, 30, 2600),
            ({'spline_flags': 0x800}, 30, 2600),
            ({'path_xyz': [(20, 0, 0), (20.96, 0, 0)]}, 30, 2600),
            ({'path_xyz': [(20, 0, 0), (5, 0, 0)]}, 30, 2600),
        ):
            with self.subTest(changes=changes, cursor=cursor, clock=clock):
                self.assertIsNone(settled_bow_gap(here, {**motion, **changes},
                                                 shot_cursor=cursor, now_ms=clock))

    def test_direct_melee_bow_and_skip_have_distinct_safety_conditions(self):
        here, target = (0, 0, 0), (25, 0, 0)
        hostile = {'entry': 7132, 'neighbor': 'hostile'}
        neutral = {'entry': 123, 'neighbor': 'neutral'}
        self.assertEqual(choose_pull_route(here, target, lambda _: [neutral], {7132}),
                         ('melee', [], []))
        self.assertEqual(choose_pull_route(here, target, lambda p: [hostile] if p[0] > 10 else [], {7132}),
                         ('bow', ['hostile'], []))
        self.assertEqual(choose_pull_route(here, target, lambda _: [hostile], {7132}),
                         ('skip', ['hostile'], [hostile]))

    def test_bow_trigger_checks_melee_landing_not_firing_position(self):
        def blockers_at(landing):
            return ['neighbor'] if landing[0] >= 20 else []

        self.assertEqual(melee_entry_blockers((0, 0, 0), (25, 0, 0), blockers_at), ['neighbor'])
        self.assertEqual(melee_entry_blockers((0, 0, 0), (15, 0, 0), blockers_at), [])
        self.assertEqual(melee_entry_blockers((23, 0, 0), (25, 0, 0), blockers_at), [])

    def test_jadefire_bow_screens_assistance_even_when_firing_spot_is_clear(self):
        # Rounded positions at r4 cursor 997: the two ADDs are over 38 yd
        # from the player but 14.63/16.62 yd from the Trickster.
        def creature(guid, entry, xyz):
            return {'guid': guid, 'entry': entry, 'health': 2000,
                    'movement': {'position_xyzo': [*xyz, 0]}}

        target = creature('target', 7107, [6564.94, -808.55, 475.90])
        caster = creature('caster', 7111, [6576.46, -799.59, 475.01])
        melee = creature('melee', 7108, [6580.63, -803.21, 474.75])
        far = creature('far', 7108, [6590.0, -803.21, 474.75])
        rows = {entry: {'faction': 90} for entry in (7107, 7108, 7111)}
        result = bow_assist_blockers(target, [target, caster, melee, far], 0, rows, set(rows), 18)
        self.assertEqual({r['guid'] for r in result}, {'caster', 'melee'})
        self.assertEqual(bow_assist_blockers(target, [target, far], 0, rows, set(rows), 18), [])

    def test_failed_pull_counts_and_melee_handoff_does_not_count_twice(self):
        self.assertEqual(bow_combat_seconds({
            'bow_pulls': [{'started_at': 100, 'finished_at': 106},
                          {'started_at': 130, 'finished_at': 134}],
            'units': [{'started_at': 130, 'finished_at': 151},
                      {'started_at': 151, 'finished_at': 160}],
        }), 36)

    def test_only_current_caster_and_target_match(self):
        def event(seq, caster, target):
            guid = bytes((1, caster))
            raw = guid + guid + struct.pack('<BIIIBQB', 1, 3018, 0, 100, 1, target, 0)
            return {'sequence': seq, 'opcode': 0x132, 'payload_base64': base64.b64encode(raw).decode()}

        state = {'event_log': [event(9, 9, 44), event(11, 8, 44), event(12, 9, 45)]}
        args = {'self_guid': '9', 'target_guid': '44', 'after': 10}
        self.assertIsNone(shot_evidence(state, **args))
        state['event_log'].append(event(13, 9, 44))
        self.assertEqual(shot_evidence(state, **args), {'status': 'hit', 'sequence': 13})
