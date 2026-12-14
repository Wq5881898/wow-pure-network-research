import unittest
from dataclasses import replace
from agent_wow_finishing import FinishingEvidence, finishing_decision


class FinishingTests(unittest.TestCase):
    def evidence(self):
        return FinishingEvidence('t', 't', 102, 21, frozenset(('t',)), 3, 100,
                                 True, True, True, (30, 32), (14, 17, 32),
                                 3200, 2100, 100, 7000, 100)

    def test102_21_not_guaranteed(self):
        # Worst seen32 crit repeated makes this prefix insufficient to certify
        # an HP100 exception. At HP102 ordinary user policy already continues.
        result = finishing_decision(self.evidence())
        self.assertFalse(result['continue'])
        self.assertEqual(result['action'], 'original_policy')

    def test102_21_bounded_normal_exchange(self):
        result = finishing_decision(replace(self.evidence(), enemy_hits=(10, 12)))
        self.assertTrue(result['continue'])

    def test102_200_not_finishing(self):
        self.assertFalse(finishing_decision(replace(self.evidence(), target_health=200))['continue'])

    def test_extra_and_unknown(self):
        for change in (dict(attacker_guids=frozenset(('t', 'x'))),
                       dict(transport_healthy=False), dict(escape_ready=False),
                       dict(next_player_swing_ms=float('nan'))):
            self.assertFalse(finishing_decision(replace(self.evidence(), **change))['continue'])

    def test_miss_cannot_extend_forever(self):
        self.assertFalse(finishing_decision(replace(self.evidence(), remaining_finishing_ms=0))['continue'])
        self.assertFalse(finishing_decision(replace(self.evidence(), no_damage_progress_ms=6400))['continue'])

    def test_dead_no_spell_action(self):
        self.assertEqual(finishing_decision(replace(self.evidence(), target_health=0))['action'], 'target_dead')

    def test_not_new_attack_or_chase(self):
        self.assertFalse(finishing_decision(replace(self.evidence(), attack_already_started=False))['continue'])
        self.assertEqual(finishing_decision(replace(self.evidence(), contact_distance=6))['action'], 'recover')


if __name__ == '__main__':
    unittest.main()
