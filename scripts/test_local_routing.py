import unittest
from agent_wow_local_routing import next_action, validate_fallback, validate_local_connection


class LocalRoutingTests(unittest.TestCase):
    def setUp(self):
        self.actual=[10,0,0];self.anchor=[0,0,0]
        self.route={'origin':self.actual,'points':[{'x':10,'y':0,'z':0},{'x':0,'y':0,'z':0}]}
        self.state={'self':{'health':200,'in_combat':False,'ghost':False}}

    def action(self,outcome='target_left_melee',**kw):
        return next_action(outcome,self.state,self.actual,self.route,self.anchor,transport_healthy=True,**kw)

    def test_normal_loss_stays_actual_position(self):
        for name in ('target_left_melee','target_missing','preconditions_not_met','candidate_unavailable'):
            result=self.action(name);self.assertEqual(result['action'],'reselect_here');self.assertEqual(result['position'],self.actual)

    def test_true_combat_recovers(self):
        self.state['self']['in_combat']=True;self.assertEqual(self.action()['action'],'unified_exit')

    def test_extra_attacker_not_ignored(self):
        self.assertEqual(self.action(attacker_guids=('extra',))['action'],'unified_exit')

    def test_cast_unknown_and_dead(self):
        self.assertEqual(self.action(cast_unknown=True)['action'],'dedicated_recovery')
        self.state['self']['health']=0;self.assertEqual(self.action()['action'],'dedicated_recovery')

    def test_fallback_actual_origin_and_endpoint(self):
        self.assertTrue(validate_fallback(self.route,self.actual,self.anchor)[0])
        self.assertFalse(validate_fallback(self.route,[11,0,0],self.anchor)[0])
        self.assertFalse(validate_fallback(self.route,self.actual,[1,0,0])[0])

    def test_local_connection_unknown_position_and_threat(self):
        corridor={'status':'OFFLINE_GEOMETRY_PASS','path':[[10,0,0],[12,0,0]],'goal':[12,0,0]}
        for known,clear,expected in ((False,True,False),(True,False,False),(True,True,True)):
            self.assertEqual(validate_local_connection(corridor,self.actual,self.route,self.anchor,position_known=known,transport_healthy=True,fresh_threats_clear=clear)[0],expected)

    def test_reward_requires_readiness(self):
        self.assertEqual(self.action('target_dead')['action'],'rest_here_then_reselect')

    def test_actual_offline_runner_policy_call(self):
        import ast
        from pathlib import Path
        source=Path('.cache/local_route_runner_offline.py').read_text()
        tree=ast.parse(source)
        node=next(n for n in ast.walk(tree) if isinstance(n,ast.Assign)
                  and any(isinstance(t,ast.Name) and t.id=='local_action' for t in n.targets))
        backend=type('Backend',(),{'submitted_position':self.actual})()
        state={**self.state,'transport_poll':{'caught_up':True}}
        env={'next_action':next_action,'outcome':'target_left_melee','state':state,
             'b':backend,'escape':self.route,'road':self.anchor,'active_attackers':lambda *args:[]}
        exec(compile(ast.Module(body=[node],type_ignores=[]),'actual runner policy call','exec'),env)
        self.assertEqual(env['local_action']['action'],'reselect_here')


if __name__=='__main__':unittest.main()
