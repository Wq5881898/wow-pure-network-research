"""Multi-class recovery, conjure, bag-rescue, and mail safety guards (CLS-01..CLS-04).

Distilled from verified WotLK 3.3.5a client experience for reuse as pure-network
expands beyond Warrior to Mage and other mana/caster classes:

- ``evaluate_recovery_gate`` (CLS-01): Strictly decoupled HP/MP readiness gate
  that forbids ``any_floor`` and separates ``need_food`` vs ``need_water``.
- ``WATER_RANKS`` / ``FOOD_RANKS`` / ``MANA_GEM_RANKS`` (CLS-03): Verified
  ascending WotLK 3.3.5a Mage conjure rank tables (fixing duplicate ``587``).
- ``pick_grey_item_to_destroy_for_conjure`` (CLS-02): Full-bag conjure self-rescue
  picking the single lowest-value non-protected grey item when ``free_slots == 0``.
- ``is_safe_mail_attachment`` (CLS-04): Rejects C.O.D. (``cod > 0``) and
  missing/malformed mail entries.

Zero external dependencies; pure stdlib Python.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, NamedTuple, Sequence


HEARTHSTONE_ITEM_ID = 6948
ITEM_CLASS_QUEST = 12


class ConjureRank(NamedTuple):
    """Single ascending WotLK 3.3.5a conjure spell/item rank entry."""

    rank: int
    spell_id: int
    item_id: int
    name: str


# Ascending WotLK 3.3.5a Mage Conjure Water ranks (Rank 1..9).
WATER_RANKS: tuple[ConjureRank, ...] = (
    ConjureRank(1, 5504, 5350, "Conjured Water"),
    ConjureRank(2, 5505, 2288, "Conjured Fresh Water"),
    ConjureRank(3, 5506, 2136, "Conjured Purified Water"),
    ConjureRank(4, 6127, 3772, "Conjured Spring Water"),
    ConjureRank(5, 10138, 8077, "Conjured Mineral Water"),
    ConjureRank(6, 10139, 8078, "Conjured Sparkling Water"),
    ConjureRank(7, 10140, 8079, "Conjured Crystal Water"),
    ConjureRank(8, 37420, 30703, "Conjured Mountain Spring Water"),
    ConjureRank(9, 27090, 22018, "Conjured Glacier Water"),
)

# Ascending WotLK 3.3.5a Mage Conjure Food ranks (Rank 1..8; Rank 2 is 597, not duplicate 587).
FOOD_RANKS: tuple[ConjureRank, ...] = (
    ConjureRank(1, 587, 5349, "Conjured Muffin"),
    ConjureRank(2, 597, 1113, "Conjured Bread"),
    ConjureRank(3, 990, 1114, "Conjured Rye"),
    ConjureRank(4, 6129, 1487, "Conjured Pumpernickel"),
    ConjureRank(5, 10144, 8075, "Conjured Sourdough"),
    ConjureRank(6, 10145, 8076, "Conjured Sweet Roll"),
    ConjureRank(7, 28612, 22895, "Conjured Cinnamon Roll"),
    ConjureRank(8, 33717, 22019, "Conjured Croissant"),
)

# Ascending WotLK 3.3.5a Mage Conjure Mana Gem ranks (Rank 1..6, Unique).
MANA_GEM_RANKS: tuple[ConjureRank, ...] = (
    ConjureRank(1, 759, 5514, "Mana Agate"),
    ConjureRank(2, 3552, 5513, "Mana Jade"),
    ConjureRank(3, 10053, 8007, "Mana Citrine"),
    ConjureRank(4, 10054, 8008, "Mana Ruby"),
    ConjureRank(5, 27101, 22044, "Mana Emerald"),
    ConjureRank(6, 42985, 33312, "Mana Sapphire"),
)

CONJURED_WATER_ITEM_IDS: frozenset[int] = frozenset(r.item_id for r in WATER_RANKS)
CONJURED_FOOD_ITEM_IDS: frozenset[int] = frozenset(r.item_id for r in FOOD_RANKS)
MANA_GEM_ITEM_IDS: frozenset[int] = frozenset(r.item_id for r in MANA_GEM_RANKS)

# Hard-protected item IDs that may NEVER be destroyed by full-bag conjure rescue.
PROTECTED_ITEM_IDS: frozenset[int] = (
    frozenset({HEARTHSTONE_ITEM_ID})
    | CONJURED_WATER_ITEM_IDS
    | CONJURED_FOOD_ITEM_IDS
    | MANA_GEM_ITEM_IDS
)


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def highest_learned_conjure_rank(
    known_spells: Sequence[int] | set[int] | frozenset[int],
    ranks: Sequence[ConjureRank],
) -> ConjureRank | None:
    """Return the highest ``ConjureRank`` present in ``known_spells`` (ascending ``ranks``)."""
    known = {int(s) for s in known_spells if not isinstance(s, bool)}
    for entry in reversed(ranks):
        if entry.spell_id in known:
            return entry
    return None


def evaluate_recovery_gate(
    hp_pct: float,
    mp_pct: float | None = None,
    *,
    uses_mana: bool = True,
    hp_floor: float = 75.0,
    mp_floor: float = 50.0,
    sync_mode: str = "decoupled",
) -> dict[str, Any]:
    """Evaluate strictly decoupled HP/MP readiness before engaging the next mob (CLS-01).

    Forbids ``any_floor`` mode so high-mana casters never pull while low on HP.
    Returns independent ``need_food`` and ``need_water`` flags so a low-HP / high-MP
    character eats food only without wasting water.
    """
    if sync_mode != "decoupled":
        raise ValueError(
            f"Unsupported sync_mode={sync_mode!r}: only 'decoupled' is permitted (CLS-01 forbids 'any_floor')"
        )
    if not _is_finite_number(hp_pct):
        raise ValueError(f"hp_pct must be finite, got {hp_pct!r}")
    if not _is_finite_number(hp_floor) or not (0.0 <= float(hp_floor) <= 100.0):
        raise ValueError(f"hp_floor must be within [0, 100], got {hp_floor!r}")
    if not _is_finite_number(mp_floor) or not (0.0 <= float(mp_floor) <= 100.0):
        raise ValueError(f"mp_floor must be within [0, 100], got {mp_floor!r}")

    hp_val = float(hp_pct)
    need_food = hp_val < float(hp_floor)

    if uses_mana:
        if mp_pct is None or not _is_finite_number(mp_pct):
            raise ValueError(f"mp_pct must be finite when uses_mana=True, got {mp_pct!r}")
        mp_val: float | None = float(mp_pct)
        need_water = mp_val < float(mp_floor)
    else:
        mp_val = float(mp_pct) if (mp_pct is not None and _is_finite_number(mp_pct)) else None
        need_water = False

    ready = (not need_food) and (not need_water)
    return {
        "ready": ready,
        "need_food": need_food,
        "need_water": need_water,
        "sync_mode": "decoupled",
        "uses_mana": bool(uses_mana),
        "hp_pct": hp_val,
        "mp_pct": mp_val,
        "hp_floor": float(hp_floor),
        "mp_floor": float(mp_floor),
    }


def _is_protected_bag_item(item: Mapping[str, Any], protected_ids: frozenset[int]) -> bool:
    raw_id = item.get("item_id", item.get("entry"))
    if _is_finite_number(raw_id) and int(raw_id) in protected_ids:
        return True
    for flag in (
        "is_hearthstone",
        "hearthstone",
        "is_quest",
        "quest_item",
        "is_quest_item",
        "is_equipped",
        "equipped",
        "is_protected",
        "protected",
        "is_conjured",
        "conjured",
        "is_soulbound",
        "soulbound",
        "bound",
        "locked",
        "is_locked",
    ):
        if item.get(flag):
            return True
    item_class = item.get("item_class", item.get("class"))
    if item_class == ITEM_CLASS_QUEST:
        return True
    if isinstance(item_class, str) and item_class.strip().lower() == "quest":
        return True
    return False


def _item_sort_key(item: Mapping[str, Any]) -> tuple[int, int, int, int, int, int]:
    raw_count = item.get("count", item.get("stack_count", 1))
    count = int(raw_count) if _is_finite_number(raw_count) and int(raw_count) > 0 else 1

    raw_unit = item.get(
        "sell_price",
        item.get("sell_price_copper", item.get("unit_price", item.get("value_copper", 0))),
    )
    unit_price = int(raw_unit) if _is_finite_number(raw_unit) and int(raw_unit) >= 0 else 0

    raw_total = item.get("total_value_copper", item.get("total_value"))
    if _is_finite_number(raw_total) and int(raw_total) >= 0:
        total_value = int(raw_total)
    else:
        total_value = unit_price * count

    raw_bag = item.get("bag", 0)
    bag = int(raw_bag) if _is_finite_number(raw_bag) else 0
    raw_slot = item.get("slot", 0)
    slot = int(raw_slot) if _is_finite_number(raw_slot) else 0
    raw_id = item.get("item_id", item.get("entry", 0))
    item_id = int(raw_id) if _is_finite_number(raw_id) else 0

    return (total_value, unit_price, count, bag, slot, item_id)


def pick_grey_item_to_destroy_for_conjure(
    bag_items: Sequence[Mapping[str, Any]],
    *,
    free_slots: int,
    need_conjure: bool,
    protected_item_ids: frozenset[int] | set[int] = PROTECTED_ITEM_IDS,
) -> Mapping[str, Any] | None:
    """Pick the single lowest-value destroyable grey item when bags are full (CLS-02).

    Returns ``None`` whenever ``not need_conjure`` or ``free_slots > 0`` or no safe
    poor-quality (``quality == 0``) item exists. Always hard-protects Hearthstone
    (``6948``), quest items, equipped items, conjured consumables/gems, and soulbound
    or explicitly protected items.
    """
    if isinstance(free_slots, bool) or not isinstance(free_slots, int) or free_slots < 0:
        raise ValueError(f"free_slots must be a non-negative int, got {free_slots!r}")
    if not need_conjure or free_slots > 0:
        return None

    hard_protected = frozenset(protected_item_ids) | frozenset({HEARTHSTONE_ITEM_ID})
    candidates: list[tuple[tuple[int, int, int, int, int, int], Mapping[str, Any]]] = []
    for item in bag_items:
        if not isinstance(item, Mapping):
            continue
        quality = item.get("quality")
        if isinstance(quality, bool) or not isinstance(quality, int) or quality != 0:
            continue
        if _is_protected_bag_item(item, hard_protected):
            continue
        candidates.append((_item_sort_key(item), item))

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0][1]


def check_mail_attachment_safety(mail_entry: Any) -> tuple[bool, str]:
    """Validate a mail entry before taking money or attachments (CLS-04).

    Returns ``(is_safe, reason)``. Rejects C.O.D. (``cod > 0``), missing required
    fields (``cod`` or mail identifier), expired mail, and malformed metadata.
    """
    if not isinstance(mail_entry, Mapping):
        return False, "invalid_mail_entry_type"

    has_id = False
    for id_key in ("mail_id", "id", "index"):
        if id_key in mail_entry:
            val = mail_entry[id_key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                return False, f"invalid_{id_key}"
            has_id = True
            break
    if not has_id:
        return False, "missing_mail_id"

    if "cod" not in mail_entry:
        return False, "missing_cod_field"
    cod = mail_entry["cod"]
    if not _is_finite_number(cod):
        return False, "invalid_cod_field"
    cod_val = float(cod)
    if cod_val < 0.0:
        return False, "negative_cod"
    if cod_val > 0.0:
        return False, "cod_blocked"

    if "money" in mail_entry and mail_entry["money"] is not None:
        money = mail_entry["money"]
        if not _is_finite_number(money) or float(money) < 0.0:
            return False, "invalid_money_field"

    if "item_count" in mail_entry and mail_entry["item_count"] is not None:
        ic = mail_entry["item_count"]
        if isinstance(ic, bool) or not isinstance(ic, int) or ic < 0:
            return False, "invalid_item_count"

    if "has_item" in mail_entry and mail_entry["has_item"] is not None:
        if not isinstance(mail_entry["has_item"], bool):
            return False, "invalid_has_item"

    if "attachments" in mail_entry and mail_entry["attachments"] is not None:
        att = mail_entry["attachments"]
        if not isinstance(att, (list, tuple)):
            return False, "invalid_attachments_field"

    if "days_left" in mail_entry and mail_entry["days_left"] is not None:
        dl = mail_entry["days_left"]
        if not _is_finite_number(dl) or float(dl) <= 0.0:
            return False, "expired_or_invalid_days_left"

    if "subject" in mail_entry and mail_entry["subject"] is not None:
        if not isinstance(mail_entry["subject"], str):
            return False, "invalid_subject"

    if "sender" in mail_entry and mail_entry["sender"] is not None:
        if not isinstance(mail_entry["sender"], str):
            return False, "invalid_sender"

    return True, "ok"


def is_safe_mail_attachment(mail_entry: Any) -> bool:
    """Return True iff ``mail_entry`` is valid and non-C.O.D. (``cod == 0``) (CLS-04)."""
    ok, _reason = check_mail_attachment_safety(mail_entry)
    return ok
