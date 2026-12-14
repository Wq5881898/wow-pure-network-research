import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_wow_jadefire_profiles import STAGE, load_profiles, select_profile
from agent_wow_jadefire_three_trial import fight_pack


class JadefireProfilesTests(unittest.TestCase):
    def setUp(self):
        self.here = [6543., -807., 474.]
        self.anchor = [6547., -1046., 444.]
        self.escape = {'origin': self.here, 'safe_anchor': self.anchor, 'points': [self.here, self.anchor]}
        self.rows = {entry: {'rank': 0} for entry in (7107, 7108, 7111)}
        self.routes = load_profiles({'stage_id': STAGE, 'map': 1, 'jadefire_three_response': {
            'profiles': ['mixed_arms_burst', 'double_betrayer_retreat'],
        }})

    def pick(self, entries, *, hp=2800, full=True, unresolved=False, bad_route=False, caught_up=True):
        units = [{'guid': str(i + 100), 'entry': e, 'type_id': 3, 'level': 53, 'health': 2500,
                  'movement': {'position_xyzo': [*self.here, 0]}} for i, e in enumerate(entries)]
        state = {'self': {'health': hp, 'max_health': 3289, 'in_combat': True},
                 'visible_objects': units[:-1] if unresolved else units,
                 'transport_poll': {'caught_up': caught_up},
                 'event_log': [{'kind': 'attack_start', 'attack': {'attacker_guid': u['guid'], 'target_guid': '9'}} for u in units]}
        escape = {**self.escape, 'origin': self.anchor} if bad_route else self.escape
        return select_profile(self.routes, state, '9', self.here, escape, self.anchor, self.rows, full_at_start=full)

    def test_third_confirmed_attacker_switches_by_composition(self):
        self.assertIsNone(self.pick((7107, 7108)))
        selected = self.pick((7111, 7108, 7107))
        self.assertEqual(selected[0], 'mixed_arms_burst')
        self.assertEqual({u['guid'] for u in selected[2]}, {'100', '101', '102'})
        selected = self.pick((7108, 7108, 7111))
        self.assertEqual(selected[0], 'double_betrayer_retreat')
        self.assertFalse(selected[1].burst)

    def test_ineligible_states_keep_existing_response(self):
        for opts in ({'hp': 1000}, {'full': False}, {'unresolved': True}, {'bad_route': True}, {'caught_up': False}):
            with self.subTest(opts=opts):
                self.assertIsNone(self.pick((7107, 7108, 7111), **opts))
        self.assertIsNone(self.pick((7107, 7108, 7111, 7108)))
        self.assertIsNone(self.pick((7108, 10648, 7111)))

    def test_configuration_limits_scope_and_validates_thresholds(self):
        config = {'profiles': ['double_betrayer_burst'], 'overrides': {'double_betrayer_burst': {'min_hp_ratio': .95}}}
        spec = {'stage_id': STAGE, 'map': 1, 'jadefire_three_response': config}
        self.assertEqual(load_profiles(spec)[(7108, 7108, 7111)][1].min_hp_ratio, .95)
        with self.assertRaises(ValueError):
            load_profiles({**spec, 'stage_id': 'another_stage'})
        with self.assertRaises(ValueError):
            load_profiles({**spec, 'jadefire_three_response': {'profiles': ['mixed_arms_burst', 'mixed_retreat']}})
        config['overrides']['double_betrayer_burst']['retreat_ratio'] = .97
        with self.assertRaises(ValueError):
            load_profiles(spec)

    def test_pack_damage_counts_only_fresh_death_evidence(self):
        pack = [{'guid': str(i), 'entry': entry, 'level': 53}
                for i, entry in enumerate((7107, 7108, 7111), 100)]
        ids = {unit['guid'] for unit in pack}
        state = {'session_id': 'fixture', 'packets': 20, 'visible_objects': [],
                 'transport_poll': {'caught_up': True},
                 'self': {'level': 54, 'health': 2200, 'max_health': 3289, 'in_combat': False, 'ghost': False},
                 'event_log': [*({'sequence': i, 'guid': unit['guid'], 'fields': {'24': 0}}
                                  for i, unit in enumerate(pack, 15)),
                               {'sequence': 19, 'guid': 'unrelated', 'fields': {'24': 0}}]}
        backend = SimpleNamespace(self_guid='9', session_id='fixture', cursor=20,
                                  submitted_position=self.here, drain=lambda: state, stream_now=lambda: 0)
        report = {'units': []}
        trial = {'pack': pack, 'trigger_cursor': 14, 'peak_attackers': 3}
        movement = Mock()
        result = fight_pack(backend, report, trial, ids, hostile=set(self.rows), rotation=None,
                            checkpoint=lambda: None, movement=movement, emergency_potion=None,
                            stopped=lambda: False, floor_ratio=.08, burst=True)
        self.assertEqual(result, 'three_killed')
        self.assertEqual(report['kills'], 3)
        self.assertEqual({unit['guid'] for unit in report['units']}, ids)
        movement.assert_not_called()
