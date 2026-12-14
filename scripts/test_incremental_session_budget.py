import unittest
from unittest.mock import patch
from agent_wow_worldstate import IncrementalWorld, DecodeError


class SessionBudgetTests(unittest.TestCase):
    def test_long_session_suffixes_do_not_permanently_disable_recovery(self):
        world=IncrementalWorld('offline','9')
        def decode(capture,state):
            if capture['packets']:
                state[3]=capture['packets'][-1]['sequence']
            return {'last_sequence':state[3]}
        with patch('agent_wow_worldstate.replay',side_effect=decode):
            for sequence in range(1,5002):
                world.apply([{'sequence':sequence}])
            self.assertEqual(world.apply([])['last_sequence'],5001)
        self.assertEqual(world.packet_count,5001)

    def test_oversized_batch_is_rejected_without_poisoning_later_drain(self):
        world=IncrementalWorld('offline','9')
        with self.assertRaises(DecodeError):
            world.apply([{'sequence':i} for i in range(1,4098)])
        self.assertEqual(world.packet_count,0)
        with patch('agent_wow_worldstate.replay',return_value={}):
            world.apply([{'sequence':1}])

    def test_cursor_gap_still_rejected(self):
        with self.assertRaises(DecodeError):
            IncrementalWorld('offline','9').apply([{'sequence':2}])

if __name__=='__main__':unittest.main()
