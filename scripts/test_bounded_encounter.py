import unittest

from agent_wow_attackers import bounded_encounter, directed_attacker_ids


def snapshot(*attackers):
    return {'self': {'level': 18},
            'visible_objects': [dict(guid=g, level=l, health=100, type_id=3, rank=0) for g,l in attackers],
            'event_log': [dict(kind='attack_start', attack={'attacker_guid': g, 'target_guid': '9'})
                          for g,_ in attackers]}


class BoundedEncounterTests(unittest.TestCase):
    def test_two_ordinary_fightable_allowed_overlevel_and_third_rejected(self):
        self.assertTrue(bounded_encounter(snapshot(('a',16), ('b',15)), '9', 'a'))
        self.assertTrue(bounded_encounter(snapshot(('a',18), ('b',19)), '9', 'a'))
        self.assertFalse(bounded_encounter(snapshot(('a',18), ('b',20)), '9', 'a'))
        self.assertFalse(bounded_encounter(snapshot(('a',16), ('b',15), ('c',14)), '9', 'a'))

    def test_hidden_attacker_is_counted_until_explicitly_cleared(self):
        state = snapshot(('a',16), ('b',15))
        state['visible_objects'].pop()
        self.assertFalse(bounded_encounter(state, '9', 'a'))
        state['event_log'].append({'guid':'b', 'fields':{'24':0}})
        self.assertEqual(directed_attacker_ids(state, '9'), {'a'})
        self.assertTrue(bounded_encounter(state, '9', 'a'))
