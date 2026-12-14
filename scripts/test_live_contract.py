import unittest
from agent_wow_live_contract import live_target,Nonprogress


def snapshot(x=10,guid='20',health=328):
    return {'transport_poll':{'caught_up':True},'visible_objects':[{
        'guid':guid,'type_id':3,'entry':4127,'level':15,'health':health,
        'movement':{'position_xyzo':[x,0,0,0]}}]}


class Tests(unittest.TestCase):
    def test_live_location_change_and_identity(self):
        _,a=live_target(snapshot(), 's','20',[0,0,0],3,100)
        _,z=live_target(snapshot(40),'s','20',[7,0,0],9,200)
        self.assertNotEqual(a['target_position_estimate'],z['target_position_estimate'])
        self.assertEqual(z['player_accepted_origin'],[7,0,0])
        with self.assertRaises(ValueError):live_target(snapshot(guid='21'),'s','20',[0,0,0],4,100)
        with self.assertRaises(ValueError):live_target(snapshot(health=0),'s','20',[0,0,0],4,100)
        with self.assertRaises(ValueError):live_target({'transport_poll':{'caught_up':True},'visible_objects':[]},'s','static_spawn13212',[0,0,0],4,100)
    def test_same_rejection_finite(self):
        n=Nonprogress(2);self.assertFalse(n.reject('20',[0,0,0],'same',3))
        self.assertTrue(n.reject('20',[0,0,0],'same',4))
        self.assertFalse(n.reject('20',[10,0,0],'same',5))


if __name__=='__main__':unittest.main()
