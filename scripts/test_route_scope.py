import unittest
from agent_wow_route_scope import RouteScope,route_hash

class ScopeTests(unittest.TestCase):
    def test_single_manifest_iterator_has_no_old_fallback(self):
        routes=[dict(route_id=k,out=[[0,0,0],[1,0,0]],back=[[1,0,0],[0,0,0]]) for k in ('newzhevra17496','newzhevra17470')]
        scope=RouteScope(['newzhevra17496'])
        runtime=scope.manifest(routes)
        self.assertEqual([r['route_id'] for r in runtime],['newzhevra17496'])
        self.assertEqual([(i,r) for i,r in enumerate(runtime) if i!=0],[])
        self.assertEqual(runtime[(0+1)%len(runtime)]['route_id'],'newzhevra17496')
    def test_hold_needs_both_reviewed_changes(self):
        old=dict(route_id='old',out=[[0,0,0]],back=[[1,0,0]])
        scope=RouteScope(['old'],[dict(route_id='old',route_hash=route_hash(old),threat_signature='raptor-scene')])
        with self.assertRaises(ValueError):scope.manifest([old])
        self.assertFalse(scope.release(old,'different-time-position',reviewed=True))
        new=dict(old,back=[[2,0,0]])
        self.assertFalse(scope.release(new,'raptor-scene',reviewed=True))
        self.assertFalse(scope.release(new,'new-scene',reviewed=False))
        self.assertTrue(scope.release(new,'new-scene',reviewed=True))
        self.assertEqual(scope.manifest([new]),[new])

if __name__=='__main__':unittest.main()
