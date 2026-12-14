import json
import unittest
from types import SimpleNamespace

from agent_wow_attackers import bind_single_attacker
from efficiency_session import recovery_evidence


class RecoveryEvidenceTests(unittest.TestCase):
    def backend(self, previous):
        attacker = {'guid':'42', 'type_id':3, 'health':100}
        state = {'self':{'in_combat':True}, 'visible_objects':[attacker],
                 'event_log':[{'kind':'attack_start', 'attack':{
                     'attacker_guid':'42','target_guid':'9'}}]}
        return SimpleNamespace(target={'guid':previous}, self_guid='9',
                               drain=lambda:state, _escape_route={'points':[1]},
                               _escape_route_target=previous)

    def test_same_attacker_keeps_preflight_escape(self):
        backend = self.backend('42')
        cached = backend._escape_route
        self.assertTrue(bind_single_attacker(backend))
        self.assertIs(backend._escape_route, cached)

    def test_changed_attacker_invalidates_escape(self):
        backend = self.backend('77')
        self.assertTrue(bind_single_attacker(backend))
        self.assertIsNone(backend._escape_route)

    def test_retreat_rejection_and_landing_survive_report_serialization(self):
        record = recovery_evidence({'final':object(), 'combat_cleared':False,
            'retreat':{'final':object(), 'outcome':'retreat_movement_rejected',
                       'rejection':'segment exceeds 15 yards',
                       'movement':[{'result':{'submittedPosition':[1,2,3]}}]}})
        restored = json.loads(json.dumps(record))
        self.assertEqual(restored['retreat']['rejection'],'segment exceeds 15 yards')
        self.assertEqual(restored['retreat']['movement'][0]['result']['submittedPosition'],[1,2,3])


if __name__ == '__main__':
    unittest.main()
