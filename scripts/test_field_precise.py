import unittest
from types import SimpleNamespace
from agent_wow_field_dispatch import dispatch_after_unit
from agent_wow_engagement_wait import await_contact
from agent_wow_near_recovery import execute


def state(combat=False,count=0):
    objs=[{'guid':str(i+20),'entry':4127,'level':15,'type_id':3,'health':328,
           'movement':{'position_xyzo':[10,0,0,0]},'server_motion':{'path_kind':'linear','start_xyz':[10,0,0],'path_xyz':[[10,0,0],[0,0,0]],'duration_ms':2000,'received_monotonic_ms':0}} for i in range(count)]
    import time
    return {'self':{'level':17,'health':394,'max_health':394,'in_combat':combat,'ghost':False},'transport_poll':{'caught_up':True,'polled_at_monotonic':time.monotonic()},'visible_objects':objs,'event_log':[{'kind':'attack_start','attack':{'attacker_guid':o['guid'],'target_guid':'9'}} for o in objs]}


class Tests(unittest.TestCase):
    def test_827_recovery_never_reoutbound(self):
        b=SimpleNamespace(drain=lambda:state(),submitted_position=[0,0,0],cursor=1838)
        m=SimpleNamespace(last_progress=1795057184.448618,start=1795057184.448618);d={};moved=[]
        self.assertFalse(dispatch_after_unit(b,m,d,lambda **_:None,lambda:1795057793.011318,move=lambda:moved.append(1)))
        self.assertEqual(moved,[]);self.assertEqual(d['stop_reason'],'global_noXP600')
    def test_approaching10_wait_to5(self):
        calls=[];b=SimpleNamespace(drain=lambda:state(True,1),submitted_position=[0,0,0],stream_now=lambda:100)
        def gate(**_):calls.append(1);return {'ready':len(calls)>1,'contact':{'distance':4 if len(calls)>1 else 10}}
        b._contact_gate=gate
        r=await_contact(b,'20',{'origin':[0,0,0],'points':[1]},clock=lambda:0,sleep=lambda _:None)
        self.assertTrue(r['ready']);self.assertEqual(len(calls),2)
    def test_extra_attacker_no_wait(self):
        b=SimpleNamespace(drain=lambda:state(True,2),submitted_position=[0,0,0],_contact_gate=lambda **_:self.fail())
        self.assertFalse(await_contact(b,'20',{'origin':[0,0,0],'points':[1]})['ready'])
    def exercise(self,combat):
        b=SimpleNamespace(submitted_position=[0,0,0],drain=lambda:state(combat),observe=lambda:state(combat))
        def rpc(name,args):
            if name=='bridge.follow_path':
                p=args['points'][-1];b.submitted_position=[p[k] for k in ('x','y','z')];return {'result':{'submittedPosition':b.submitted_position}}
            return {'result':{}}
        b.rpc=rpc;events=[];far=[];route={'origin':[0,0,0],'near_anchor':[7,0,0],'safe_anchor':[100,0,0],'points':[{'x':i,'y':0,'z':0} for i in range(101)]}
        r=execute(b,route,lambda *_:True,events.append,lambda *a:far.append(a) or {'combat_cleared':True})
        return events,far,r
    def test_near_clear_can_rest(self):
        events,far,r=self.exercise(False);self.assertFalse(far);self.assertEqual(r['outcome'],'near_clear')
    def test_near_combat_immediate_far(self):
        events,far,r=self.exercise(True);self.assertEqual(len(far),1);self.assertEqual(events[-1]['selected'],'far')
    def test_stillcombat_risk_must_not_interrupt_far(self):
        b=SimpleNamespace(submitted_position=[0,0,0],drain=lambda:state(True),observe=lambda:state(True))
        def rpc(name,args):
            if name=='bridge.follow_path':
                p=args['points'][-1];b.submitted_position=[p[k] for k in ('x','y','z')]
                return {'result':{'submittedPosition':b.submitted_position}}
            return {'result':{}}
        b.rpc=rpc;far=[]
        route={'origin':[0,0,0],'near_anchor':[7,0,0],'safe_anchor':[100,0,0],'points':[{'x':i,'y':0,'z':0} for i in range(101)]}
        execute(b,route,lambda *_:self.fail('stillcombat must not assess stationary clearance'),lambda _:None,lambda *a:far.append(a) or {'combat_cleared':True})
        self.assertEqual(len(far),1)
    def test_missing_origin_no_movement(self):
        b=SimpleNamespace(submitted_position=[1,0,0],rpc=lambda *a:self.fail())
        with self.assertRaises(RuntimeError):execute(b,{'origin':[0,0,0]},None,None,None)


if __name__=='__main__':unittest.main()
