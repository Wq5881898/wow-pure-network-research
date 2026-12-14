import unittest
from types import SimpleNamespace
from agent_wow_contact_reconcile import contact


class Tests(unittest.TestCase):
    def test_true_movement_then_fresh_contact(self):
        calls=[]
        b=SimpleNamespace(drain=lambda:{'self':{'in_combat':False}},
                          submitted_position=[0,0,0],_refresh_target=lambda:None)
        def once(*a,**k):
            calls.append(1)
            return {'ready':len(calls)==2,'contact':{'distance':3 if len(calls)==2 else 17}}
        gate=contact(b,[],lambda _:None,{},once,clock=lambda:0)
        self.assertTrue(gate['ready']);self.assertEqual(len(calls),2)
    def test_combat_never_replans(self):
        b=SimpleNamespace(drain=lambda:{'self':{'in_combat':True}},
                          _contact_gate=lambda **_:{'ready':True})
        self.assertTrue(contact(b,[],None,{},lambda *a,**k:self.fail())['ready'])
    def test_bounded_and_no_io_after_gate(self):
        b=SimpleNamespace(drain=lambda:{'self':{'in_combat':False}},submitted_position=[0,0,0],_refresh_target=lambda:None)
        events=[]
        gate=contact(b,[],None,{},lambda *a,**k:events.append('gate') or {'ready':True},record=lambda _:events.append('IO'))
        self.assertEqual(events,['gate']);self.assertTrue(gate['ready'])
if __name__=='__main__':unittest.main()
