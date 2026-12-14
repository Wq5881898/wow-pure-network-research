import unittest
from agent_wow_candidate_domain import candidate_domain


class Tests(unittest.TestCase):
    def test_three_real_samples_enter_dynamic_assessment(self):
        data=[([140.72345,-3020.23657,92.62998],[167.42029,-2923.9001,92.43644]),
              ([238.48360,-3382.83301,36.51259],[255.99998,-3306.6665,55.73333]),
              ([206.054,-3250.83813,69.45043],[255.99998,-3306.6665,55.73333])]
        for pos,origin in data:
            self.assertTrue(candidate_domain({'guid':'live','entry':3242,'level':14,'position':pos},
                                            {'out':[origin],'back':[origin]},origin))
    def test_far_banned_high_or_missing_exit(self):
        obj={'guid':'live','entry':3242,'level':14,'position':[151,0,0]};r={'out':[[0,0,0]],'back':[[0,0,0]]}
        self.assertFalse(candidate_domain(obj,r,[0,0,0]))
        obj['position']=[3,0,0];obj['level']=18;self.assertFalse(candidate_domain(obj,r,[0,0,0]))
        obj['level']=14;obj['guid']='17379391016515169313';self.assertFalse(candidate_domain(obj,r,[0,0,0]))
        obj['guid']='live';self.assertFalse(candidate_domain(obj,{'out':[[0,0,0]]},[0,0,0]))
if __name__=='__main__':unittest.main()
