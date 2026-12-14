import unittest
from agent_wow_candidate_memory import CandidateMemory, threat_signature


class CandidateMemoryTests(unittest.TestCase):
    def setUp(self):
        self.m = CandidateMemory(['danger'], {'respawn-a': 'spawn1', 'respawn-b': 'spawn1'})
        self.risks = [{'guid': 'enemy', 'blocked': True, 'reason': 'first50', 'risk_band': 'inside'}]
        self.kw = dict(routehash='route', risks=self.risks, now=10)
        self.m.record('a', reason='stage exhausted', ttl=275, **self.kw)

    def test_both_entrypoints_and_expiry(self):
        for entrypoint in ('selector', 'planner'):
            self.assertFalse(self.m.allowed('a', entrypoint=entrypoint, **self.kw))
            self.assertTrue(self.m.allowed('a', entrypoint=entrypoint, **dict(self.kw, now=285)))

    def test_new_guid_and_material_risk(self):
        self.assertTrue(self.m.allowed('new', entrypoint='selector', **self.kw))
        self.assertTrue(self.m.allowed('a', entrypoint='planner', **dict(self.kw, risks=[])))
        changed = [dict(self.risks[0], risk_band='outside')]
        self.assertTrue(self.m.allowed('a', entrypoint='planner', **dict(self.kw, risks=changed)))

    def test_no_timestamp_jitter_or_harmless_invalidation(self):
        changed = [dict(self.risks[0], timestamp=999, position=[1.01, 2, 3]),
                   {'guid': 'far-neutral', 'position': [1000, 2, 3]},
                   {'guid': 'critter', 'hostile': False}]
        self.assertEqual(threat_signature(changed), threat_signature(self.risks))
        self.assertFalse(self.m.allowed('a', entrypoint='planner', **dict(self.kw, risks=changed)))

    def test_real_danger_not_erased_by_classification(self):
        self.assertNotEqual(threat_signature([]), threat_signature([
            {'guid': 'critter', 'hostile': False, 'actual_attacker': True}]))

    def test_scenehold_and_danger(self):
        self.m.record('scene', reason='scene', scenehold=True, **self.kw)
        self.m.record('scene', reason='ordinary', **dict(self.kw, routehash='new', risks=[]))
        self.assertTrue(self.m.blocks['scene'].scenehold)
        for entrypoint in ('selector', 'planner'):
            self.assertFalse(self.m.allowed('scene', entrypoint=entrypoint, **dict(self.kw, now=9999)))
            self.assertFalse(self.m.allowed('scene', entrypoint=entrypoint, reviewed=True,
                                           **dict(self.kw, routehash='new')))
            self.assertTrue(self.m.allowed('scene', entrypoint=entrypoint, reviewed=True,
                                          **dict(self.kw, routehash='new', risks=[])))
            self.assertFalse(self.m.allowed('danger', entrypoint=entrypoint, reviewed=True,
                                           **dict(self.kw, routehash='new', risks=[], now=9999)))

    def test_static_membership_and_empty_ttl(self):
        self.m.observe('view1', ['respawn-a', 'a'])
        self.m.observe('view2', ['respawn-b', 'b'])
        self.assertEqual(self.m.shared('view1', 'view2'), {'spawn1'})
        self.m.record_empty('pool', ['a'], now=10)
        self.assertFalse(self.m.can_visit('pool', ['a'], now=20))
        self.assertTrue(self.m.can_visit('pool', ['new'], now=20))
        self.assertTrue(self.m.can_visit('pool', ['a'], now=190))

    def test_exception_recorded_and_direct_planner_blocked(self):
        def fail():
            raise RuntimeError('no surface')
        with self.assertRaisesRegex(RuntimeError, 'no surface'):
            self.m.attempt('new', fail, **self.kw)
        self.assertEqual(self.m.blocks['new'].reason, 'no surface')
        self.assertIsNone(self.m.attempt('new', lambda: self.fail('called twice'), **self.kw))

    def test_pool_same_members_different_views_and_new_guid(self):
        self.m.record_pool(['a', 'b'], reason='exhausted', **self.kw)
        for entrypoint in ('selector', 'planner'):
            self.assertFalse(self.m.pool_allowed(['b', 'a'], entrypoint=entrypoint, **self.kw))
            self.assertTrue(self.m.pool_allowed(['a', 'b', 'new'], entrypoint=entrypoint, **self.kw))
            self.assertTrue(self.m.pool_allowed(['a', 'b'], entrypoint=entrypoint,
                                              **dict(self.kw, risks=[])))


if __name__ == '__main__':
    unittest.main()
