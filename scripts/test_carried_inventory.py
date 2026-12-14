import unittest
from sell_gray_once import backpack_guids


class CarriedTests(unittest.TestCase):
    def test_only_equipped_owned_container_contents_are_carried(self):
        state={'event_log':[
            {'guid':'9','fields':{'362':100,'370':200}},
            {'guid':'100','kind':2,'fields':{'6':9,'64':2,'66':300,'68':400}},
            {'guid':'999','kind':2,'fields':{'6':9,'64':1,'66':500}}]}
        self.assertEqual(backpack_guids(state),{'200','300','400'})
    def test_foreign_container_and_unknown_size_are_not_sellable(self):
        state={'event_log':[{'guid':'9','fields':{'362':100}},
                            {'guid':'100','fields':{'6':8,'64':6,'66':300}}]}
        self.assertEqual(backpack_guids(state),set())
