"""Unit tests for multi-class recovery, conjure ranks, full-bag rescue, and mail guards."""
from __future__ import annotations

import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_wow_class_safety import (
    FOOD_RANKS,
    HEARTHSTONE_ITEM_ID,
    MANA_GEM_RANKS,
    WATER_RANKS,
    check_mail_attachment_safety,
    evaluate_recovery_gate,
    highest_learned_conjure_rank,
    is_safe_mail_attachment,
    pick_grey_item_to_destroy_for_conjure,
)


class RecoveryGateTests(unittest.TestCase):
    def test_mana_high_hp_low_eats_food_only_and_blocks_pull(self) -> None:
        # CLS-01 core regression: 90% MP / 60% HP mage must NOT pull and must NOT waste water.
        gate = evaluate_recovery_gate(60.0, 90.0, uses_mana=True, hp_floor=75.0, mp_floor=50.0)
        self.assertFalse(gate["ready"])
        self.assertTrue(gate["need_food"])
        self.assertFalse(gate["need_water"])
        self.assertEqual(gate["sync_mode"], "decoupled")

    def test_hp_high_mp_low_drinks_water_only(self) -> None:
        gate = evaluate_recovery_gate(95.0, 35.0, uses_mana=True, hp_floor=75.0, mp_floor=50.0)
        self.assertFalse(gate["ready"])
        self.assertFalse(gate["need_food"])
        self.assertTrue(gate["need_water"])

    def test_both_low_and_both_ready(self) -> None:
        low = evaluate_recovery_gate(50.0, 20.0, uses_mana=True, hp_floor=75.0, mp_floor=50.0)
        self.assertFalse(low["ready"])
        self.assertTrue(low["need_food"])
        self.assertTrue(low["need_water"])

        ready = evaluate_recovery_gate(75.0, 50.0, uses_mana=True, hp_floor=75.0, mp_floor=50.0)
        self.assertTrue(ready["ready"])
        self.assertFalse(ready["need_food"])
        self.assertFalse(ready["need_water"])

    def test_non_mana_class_ignores_mp(self) -> None:
        gate = evaluate_recovery_gate(80.0, None, uses_mana=False, hp_floor=75.0, mp_floor=50.0)
        self.assertTrue(gate["ready"])
        self.assertFalse(gate["need_food"])
        self.assertFalse(gate["need_water"])

    def test_any_floor_sync_mode_strictly_forbidden(self) -> None:
        with self.assertRaises(ValueError):
            evaluate_recovery_gate(60.0, 95.0, sync_mode="any_floor")


class ConjureRankTableTests(unittest.TestCase):
    def test_ascending_rank_uniqueness_and_food_587_fix(self) -> None:
        for table, expected_len in (
            (WATER_RANKS, 9),
            (FOOD_RANKS, 8),
            (MANA_GEM_RANKS, 6),
        ):
            self.assertEqual(len(table), expected_len)
            ranks = [entry.rank for entry in table]
            spells = [entry.spell_id for entry in table]
            items = [entry.item_id for entry in table]
            self.assertEqual(ranks, list(range(1, expected_len + 1)))
            self.assertEqual(len(set(spells)), expected_len)
            self.assertEqual(len(set(items)), expected_len)

        # Verify the historical duplicate 587 bug is fixed (Rank 1=587, Rank 2=597).
        self.assertEqual(FOOD_RANKS[0].spell_id, 587)
        self.assertEqual(FOOD_RANKS[1].spell_id, 597)
        self.assertEqual(WATER_RANKS[0].spell_id, 5504)
        self.assertEqual(WATER_RANKS[-1].spell_id, 27090)
        self.assertEqual(MANA_GEM_RANKS[0].spell_id, 759)
        self.assertEqual(MANA_GEM_RANKS[-1].spell_id, 42985)

        best = highest_learned_conjure_rank({5504, 6127, 10140}, WATER_RANKS)
        self.assertIsNotNone(best)
        assert best is not None
        self.assertEqual((best.rank, best.spell_id, best.item_id), (7, 10140, 8079))


class FullBagConjureRescueTests(unittest.TestCase):
    def test_picks_single_lowest_value_grey_when_full_and_need_conjure(self) -> None:
        bag_items = [
            {"bag": 0, "slot": 1, "item_id": HEARTHSTONE_ITEM_ID, "quality": 1, "sell_price": 0},
            {"bag": 0, "slot": 2, "item_id": 1001, "quality": 0, "sell_price": 50, "count": 2},  # 100c
            {"bag": 1, "slot": 3, "item_id": 1002, "quality": 0, "sell_price": 12, "count": 1},  # 12c (lowest)
            {"bag": 1, "slot": 4, "item_id": 1003, "quality": 1, "sell_price": 1, "count": 1},   # white (never)
            {"bag": 2, "slot": 1, "item_id": 1004, "quality": 2, "sell_price": 5, "count": 1},   # green (never)
        ]
        chosen = pick_grey_item_to_destroy_for_conjure(bag_items, free_slots=0, need_conjure=True)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen["item_id"], 1002)

        # Not triggered if bags have space or conjure is not needed.
        self.assertIsNone(pick_grey_item_to_destroy_for_conjure(bag_items, free_slots=1, need_conjure=True))
        self.assertIsNone(pick_grey_item_to_destroy_for_conjure(bag_items, free_slots=0, need_conjure=False))

    def test_hearthstone_quest_and_equipped_never_destroyed(self) -> None:
        # Even if metadata anomalously marks Hearthstone 6948 as quality=0 and caller passes empty protected set!
        protected_items = [
            {"bag": 0, "slot": 1, "item_id": HEARTHSTONE_ITEM_ID, "quality": 0, "sell_price": 0},
            {"bag": 0, "slot": 2, "item_id": 2001, "quality": 0, "sell_price": 1, "is_quest": True},
            {"bag": 0, "slot": 3, "item_id": 2002, "quality": 0, "sell_price": 1, "item_class": 12},
            {"bag": 0, "slot": 4, "item_id": 2003, "quality": 0, "sell_price": 1, "is_equipped": True},
            {"bag": 0, "slot": 5, "item_id": 2004, "quality": 0, "sell_price": 1, "is_soulbound": True},
            {"bag": 0, "slot": 6, "item_id": 5350, "quality": 0, "sell_price": 0},  # Conjured Water
        ]
        chosen = pick_grey_item_to_destroy_for_conjure(
            protected_items,
            free_slots=0,
            need_conjure=True,
            protected_item_ids=set(),
        )
        # Even with empty protected_item_ids, Hearthstone 6948 / quest / equipped / soulbound
        # remain hard-protected; only item 5350 (conjured water) became eligible when cleared.
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen["item_id"], 5350)
        hearth_only = [
            {"bag": 0, "slot": 1, "item_id": HEARTHSTONE_ITEM_ID, "quality": 0, "sell_price": 0},
            {"bag": 0, "slot": 2, "item_id": 2001, "quality": 0, "sell_price": 1, "is_quest": True},
            {"bag": 0, "slot": 3, "item_id": 2002, "quality": 0, "sell_price": 1, "item_class": "Quest"},
            {"bag": 0, "slot": 4, "item_id": 2003, "quality": 0, "sell_price": 1, "is_equipped": True},
        ]
        self.assertIsNone(
            pick_grey_item_to_destroy_for_conjure(
                hearth_only,
                free_slots=0,
                need_conjure=True,
                protected_item_ids=set(),
            )
        )
        # With default protected_item_ids, conjured water 5350 is also protected.
        self.assertIsNone(
            pick_grey_item_to_destroy_for_conjure(
                protected_items,
                free_slots=0,
                need_conjure=True,
            )
        )


class MailAttachmentGuardTests(unittest.TestCase):
    def test_valid_non_cod_mail_accepted(self) -> None:
        mail = {
            "mail_id": 42,
            "sender": "BankAlt",
            "subject": "Lv40 gear",
            "money": 15000,
            "cod": 0,
            "has_item": True,
            "item_count": 3,
            "days_left": 29.5,
        }
        self.assertTrue(is_safe_mail_attachment(mail))
        self.assertEqual(check_mail_attachment_safety(mail), (True, "ok"))

    def test_cod_and_malformed_mail_rejected(self) -> None:
        bad_cases = [
            ({"mail_id": 1, "cod": 10000, "has_item": True}, "cod_blocked"),
            ({"mail_id": 2, "cod": -1, "has_item": True}, "negative_cod"),
            ({"mail_id": 3, "has_item": True}, "missing_cod_field"),
            ({"cod": 0, "has_item": True}, "missing_mail_id"),
            ({"mail_id": 4, "cod": False}, "invalid_cod_field"),
            ({"mail_id": 5, "cod": "0"}, "invalid_cod_field"),
            ({"mail_id": 6, "cod": 0, "money": -5}, "invalid_money_field"),
            ({"mail_id": 7, "cod": 0, "days_left": 0}, "expired_or_invalid_days_left"),
            (None, "invalid_mail_entry_type"),
            ({}, "missing_mail_id"),
        ]
        for entry, expected_reason in bad_cases:
            self.assertFalse(is_safe_mail_attachment(entry), f"Should reject {entry!r}")
            ok, reason = check_mail_attachment_safety(entry)
            self.assertFalse(ok)
            self.assertEqual(reason, expected_reason)


if __name__ == "__main__":
    unittest.main()
