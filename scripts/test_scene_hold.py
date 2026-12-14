import unittest
from agent_wow_scene_hold import held,release,geometry_hash,risk_signature
from agent_wow_candidate_domain import candidate_domain
class Test(unittest.TestCase):
 def test_same_scene_repeated_skip_and_reviewed_release(self):
  route={'out':[[0,0,0],[100,0,0]],'back':[[100,0,0],[0,0,0]],'entry_allowlist':[3425]}
  o={'guid':'x','entry':3425,'level':14,'position':[5,0,0]};neighbors=[{'guid':'n','entry':3425,'level':15,'position':[8,0,0]}]
  row={'route_hash':geometry_hash(route),'neighbor_signature':risk_signature(neighbors),'reviewed_release':False};route['scene_holds']={'x':row}
  for _ in range(4):self.assertFalse(candidate_domain(o,route,[0,0,0]))
  self.assertFalse(release(row,route,neighbors,reviewed=True))
  changed=dict(route,out=[[0,0,0],[0,100,0]])
  self.assertFalse(release(row,changed,neighbors,reviewed=True))
  self.assertTrue(release(row,changed,[],reviewed=True));self.assertFalse(held(o,route))
if __name__=='__main__':unittest.main()
