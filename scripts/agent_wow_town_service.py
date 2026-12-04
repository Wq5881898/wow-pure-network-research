"""Reusable post-kill auto-loot and town vendor sell/repair service.

Works for any character GUID and any versioned stage JSON that declares a
validated `town_service` block (anchor <-> vendor Detour surface paths).
Can be called in-session by `scripts/agent_wow_rectangle_worker.py` or run
standalone from WoWLab WSL:

  python3 -B scripts/agent_wow_town_service.py data/stages/21_22_barrens_south.json <run_id> --char-guid 9
"""
import argparse
import base64
import json
import math
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_attackers import active_attackers, directed_attacker_ids
from agent_wow_escape_control import _chunk_ok
from agent_wow_rectangle_return import return_chunks

DEFAULT_GRAY_PRICE_FILE = ROOT / 'data/gray_item_prices.json'
DEFAULT_WHITE_TRASH_FILE = ROOT / 'data/white_vendor_trash_prices.json'
HEARTHSTONE_ENTRY = 6948

# Verified against local AzerothCore src/server/game/Entities/Item/Item.h (InventoryResult):
# EQUIP_ERR_BAG_FULL=4, EQUIP_ERR_INVENTORY_FULL=50, EQUIP_ERR_BAG_FULL3=53,
# EQUIP_ERR_BAG_FULL4=56, EQUIP_ERR_BAG_FULL6=62.
BAG_FULL_ERROR_CODES = frozenset({4, 50, 53, 56, 62})

TOWN_MOVE_MAX_SEGMENT = 12
TOWN_MOVE_MAX_TOTAL = 30
VENDOR_INTERACT_RADIUS = 5.0


def load_gray_prices(path=None):
    """Load offline-exported Quality=0 sellable gray item prices {entry: copper}."""
    p = Path(path) if path is not None else DEFAULT_GRAY_PRICE_FILE
    if not p.is_file() and not p.is_absolute():
        p = ROOT / p
    if not p.is_file():
        return {}
    raw = json.loads(p.read_text(encoding='utf-8'))
    table = raw.get('prices') if isinstance(raw, dict) and 'prices' in raw else raw
    if not isinstance(table, dict):
        return {}
    out = {}
    for k, v in table.items():
        try:
            entry = int(k)
            price = int(v)
        except (TypeError, ValueError):
            continue
        if entry > 0 and price > 0:
            out[entry] = price
    return out


def load_white_trash_prices(path=None):
    """Load offline-exported safe white trade/misc vendor trash prices {entry: copper}."""
    p = Path(path) if path is not None else DEFAULT_WHITE_TRASH_FILE
    return load_gray_prices(p)


def parse_vendor_inventory(raw):
    """Decode SMSG_LIST_INVENTORY (0x19F) payload into (vendor_guid_str, offers)."""
    if len(raw) < 9:
        raise ValueError('truncated vendor list')
    guid, count = struct.unpack_from('<QB', raw)
    if count > 150 or len(raw) != 9 + 32 * count:
        raise ValueError('vendor row length mismatch')
    rows = []
    for index in range(count):
        slot, item, display, stock, price, durability, buy_count, extended = struct.unpack_from(
            '<IIIiIIII', raw, 9 + 32 * index
        )
        rows.append({
            'slot': int(slot),
            'item': int(item),
            'display': int(display),
            'stock': int(stock),
            'price': int(price),
            'durability': int(durability),
            'buy_count': max(1, int(buy_count)),
            'extended': int(extended),
        })
    return str(guid), rows


def _rebuild_live_fields(state):
    """Reconstruct current live object fields from event_log with create/destroy resets."""
    fields = {}
    created = set()
    for event in (state or {}).get('event_log', []):
        kind = event.get('kind')
        if kind in (4, 5):
            for key in event.get('guids', []):
                fields.pop(str(key), None)
                created.discard(str(key))
            continue
        guid = event.get('guid')
        if guid is None:
            continue
        g = str(guid)
        if kind in (2, 3):
            fields[g] = {}
            created.add(g)
        ev_fields = event.get('fields')
        if ev_fields:
            fields.setdefault(g, {}).update(ev_fields)
    return fields, created


def _guid_pair(obj_fields, index):
    lo = obj_fields.get(str(index), 0)
    hi = obj_fields.get(str(index + 1), 0)
    if not isinstance(lo, int) or not isinstance(hi, int):
        return None
    val = lo | (hi << 32)
    return str(val) if val > 0 else None


def read_coinage(state, self_guid='9'):
    """Read current PLAYER_FIELD_COINAGE (field 1170) for self_guid."""
    fields, created = _rebuild_live_fields(state)
    g = str(self_guid)
    me = fields.get(g)
    if me is None:
        return None
    if '1170' in me and isinstance(me['1170'], int):
        return int(me['1170'])
    return 0 if g in created else None


def read_equipped_durability(state, self_guid='9'):
    """Inspect equipped slots 0..18 durability from live object fields."""
    fields, created = _rebuild_live_fields(state)
    me = fields.get(str(self_guid), {})
    equipped = []
    for slot in range(19):
        item_guid = _guid_pair(me, 324 + 2 * slot)
        if not item_guid:
            continue
        item = fields.get(item_guid, {})
        cur = int(item.get('60', 0)) if isinstance(item.get('60', 0), int) else 0
        mx = int(item.get('61', 0)) if isinstance(item.get('61', 0), int) else 0
        max_tx = '61' in item and mx > 0
        cur_tx = '60' in item
        ratio = round(cur / mx, 4) if max_tx else 1.0
        equipped.append({
            'slot': slot,
            'guid': item_guid,
            'entry': item.get('3'),
            'durability': cur,
            'max_durability': mx,
            'ratio': ratio,
            'current_transmitted': cur_tx,
            'current_known': cur_tx or item_guid in created,
            'maximum_transmitted': max_tx,
        })
    return equipped


def min_equipped_durability_ratio(equipped):
    ratios = [
        float(item['durability']) / float(item['max_durability'])
        for item in (equipped or ())
        if item.get('maximum_transmitted') and (item.get('max_durability') or 0) > 0
    ]
    return min(ratios) if ratios else 1.0


def carried_item_slots(state, self_guid='9'):
    """Return carried (bag, slot, item_guid) for backpack (23..38) and equipped bags (19..22).

    Never returns equipped gear slots (0..18) or equipped bag containers themselves.
    Handles creation-zero high GUID halves for low numeric player GUIDs.
    """
    fields, _ = _rebuild_live_fields(state)
    g = str(self_guid)
    me = fields.get(g, {})
    rows = []
    total_slots = 16
    for slot in range(23, 39):
        item_guid = _guid_pair(me, 324 + 2 * slot)
        if item_guid:
            rows.append((255, slot, item_guid))
    for bag in range(19, 23):
        bag_guid = _guid_pair(me, 324 + 2 * bag)
        if not bag_guid:
            continue
        bf = fields.get(bag_guid, {})
        owner = _guid_pair(bf, 6)
        slots = bf.get('64')
        if owner != g or not isinstance(slots, int) or not (1 <= slots <= 36):
            continue
        total_slots += slots
        for index in range(slots):
            item_guid = _guid_pair(bf, 66 + 2 * index)
            if item_guid:
                rows.append((bag, index, item_guid))
    unique = [row for row in rows if sum(r[2] == row[2] for r in rows) == 1]
    return unique, total_slots


def find_sellable_items(
    state,
    self_guid,
    gray_prices,
    *,
    extra_prices=None,
    white_trash_prices=None,
    explicit_sell_prices=None,
    protected_entries=None,
    respect_quests=True,
):
    """Identify sellable bag stacks matching verified gray/white/explicit prices.

    Equipped items, bags, Hearthstone (6948), and explicitly protected entries
    (such as usable food/drink) are always excluded.
    """
    g = str(self_guid)
    protected = {HEARTHSTONE_ENTRY}
    if protected_entries:
        for e in protected_entries:
            try:
                protected.add(int(e))
            except (TypeError, ValueError):
                continue

    eff_prices = {
        int(k): int(v)
        for k, v in (gray_prices or {}).items()
        if int(v) > 0 and int(k) not in protected
    }
    has_quests = bool(((state or {}).get('self') or {}).get('quest_log'))
    for table in (white_trash_prices, extra_prices):
        if table and not (respect_quests and has_quests):
            for k, v in table.items():
                try:
                    ek, ev = int(k), int(v)
                except (TypeError, ValueError):
                    continue
                if ek > 0 and ev > 0 and ek not in protected:
                    eff_prices[ek] = ev
    if explicit_sell_prices:
        for k, v in explicit_sell_prices.items():
            try:
                ek, ev = int(k), int(v)
            except (TypeError, ValueError):
                continue
            if ek > 0 and ev > 0 and ek not in protected:
                eff_prices[ek] = ev

    slots, _ = carried_item_slots(state, g)
    by_guid = {str(o.get('guid')): o for o in (state or {}).get('visible_objects', [])}
    out = []
    for bag, slot, item_guid in slots:
        obj = by_guid.get(item_guid)
        if not obj or obj.get('type_id') != 1:
            continue
        if str(obj.get('owner_guid')) != g:
            continue
        if obj.get('stack_transmitted') is not True:
            continue
        count = obj.get('stack_count')
        entry = obj.get('entry')
        if not isinstance(count, int) or count <= 0 or entry not in eff_prices:
            continue
        price = eff_prices[entry]
        out.append({
            'bag': bag,
            'slot': slot,
            'guid': item_guid,
            'entry': int(entry),
            'count': int(count),
            'price_each': int(price),
            'total_price': int(count) * int(price),
        })
    return out


def _is_safe_idle(state, self_guid):
    me = (state or {}).get('self') or {}
    if me.get('ghost') or (me.get('health') or 0) <= 0:
        return False
    if me.get('in_combat') is not False:
        return False
    if directed_attacker_ids(state, self_guid) or active_attackers(state, self_guid):
        return False
    if state.get('errors') or not (state.get('transport_poll') or {}).get('caught_up'):
        return False
    return True


def loot_corpse_safe(
    backend,
    target_guid,
    self_guid='9',
    *,
    loot_timeout=1.5,
    take_timeout=1.5,
    clock=time.monotonic,
    sleep=time.sleep,
):
    """Best-effort, combat-interruptible post-kill loot for a freshly killed mob.

    Never raises into the grind loop. Stops looting immediately on combat/add
    or bag-full error (EQUIP_ERR_INVENTORY_FULL / EQUIP_ERR_BAG_FULL*).
    """
    t0 = clock()
    g = str(self_guid)
    tguid = str(target_guid)
    res = {
        'guid': tguid,
        'status': 'skipped',
        'items_seen': 0,
        'items_taken': [],
        'bags_full': False,
        'elapsed_s': 0.0,
    }

    def finish(status, **extra):
        res['status'] = status
        res['elapsed_s'] = round(max(0.0, clock() - t0), 3)
        res.update(extra)
        return res

    try:
        state = backend.drain()
    except Exception as exc:
        return finish('drain_error', error=repr(exc))

    if not _is_safe_idle(state, g):
        return finish('skipped_unsafe')

    corpse = next((o for o in state.get('visible_objects', []) if str(o.get('guid')) == tguid), None)
    if corpse is None:
        return finish('corpse_missing')
    # Brief wait if death update hasn't populated dynamic_flags yet.
    if not corpse.get('dynamic_flags_transmitted'):
        wait_until = clock() + 0.25
        while clock() < wait_until:
            sleep(0.05)
            state = backend.drain()
            if not _is_safe_idle(state, g):
                return finish('interrupted_combat')
            corpse = next((o for o in state.get('visible_objects', []) if str(o.get('guid')) == tguid), None)
            if corpse is None or corpse.get('dynamic_flags_transmitted'):
                break
    if corpse is None:
        return finish('corpse_missing')
    if corpse.get('dynamic_flags_transmitted') and not corpse.get('lootable'):
        return finish('empty_corpse')

    opened = False
    try:
        open_seq = int(getattr(backend, 'cursor', 0) or 0)
        reply = backend.rpc('bridge.open_loot', {'guid': tguid})
        if isinstance(reply, dict) and 'error' in reply:
            return finish('open_rejected', error=reply.get('error'))
        opened = True

        loot_resp = None
        open_deadline = clock() + float(loot_timeout)
        while clock() < open_deadline:
            state = backend.drain()
            if not _is_safe_idle(state, g):
                return finish('interrupted_combat')
            replies = [
                ev['loot'] for ev in state.get('event_log', [])
                if ev.get('opcode') == 0x160
                and int(ev.get('sequence') or 0) > open_seq
                and str((ev.get('loot') or {}).get('guid')) == tguid
            ]
            if replies:
                loot_resp = replies[-1]
                break
            sleep(0.06)

        if loot_resp is None:
            return finish('no_loot_response')
        if loot_resp.get('loot_type') == 0:
            opened = False
            return finish('loot_error', loot_error=loot_resp.get('error'))

        items = list(loot_resp.get('items') or [])
        res['items_seen'] = len(items)
        if not items:
            return finish('no_items')

        for item in items:
            state = backend.drain()
            if not _is_safe_idle(state, g):
                return finish('interrupted_combat')
            slot = int(item['slot'])
            entry = int(item['entry'])
            count = int(item.get('count') or 1)
            before_seq = int(getattr(backend, 'cursor', 0) or 0)
            take_reply = backend.rpc('bridge.take_loot', {'slot': slot})
            if isinstance(take_reply, dict) and 'error' in take_reply:
                return finish('take_rejected', error=take_reply.get('error'))

            taken = False
            take_deadline = clock() + float(take_timeout)
            while clock() < take_deadline:
                state = backend.drain()
                if not _is_safe_idle(state, g):
                    return finish('interrupted_combat')
                inv_fails = [
                    ev for ev in state.get('event_log', [])
                    if ev.get('kind') == 'inventory_failure'
                    and int(ev.get('sequence') or 0) > before_seq
                ]
                if any(ev.get('inventory_error_code') in BAG_FULL_ERROR_CODES for ev in inv_fails):
                    res['bags_full'] = True
                    return finish('bags_full', error_codes=[ev.get('inventory_error_code') for ev in inv_fails])
                removed = any(
                    ev.get('opcode') == 0x162
                    and int(ev.get('sequence') or 0) > before_seq
                    and (ev.get('loot') or {}).get('slot_removed') == slot
                    for ev in state.get('event_log', [])
                )
                pushed = [
                    ev['loot'] for ev in state.get('event_log', [])
                    if ev.get('opcode') == 0x166
                    and int(ev.get('sequence') or 0) > before_seq
                    and str((ev.get('loot') or {}).get('player_guid')) == g
                    and (ev.get('loot') or {}).get('entry') == entry
                ]
                if removed or pushed:
                    taken = True
                    res['items_taken'].append({
                        'slot': slot,
                        'entry': entry,
                        'count': int(pushed[-1].get('count', count)) if pushed else count,
                        'confirmed_push': bool(pushed),
                        'slot_removed': bool(removed),
                    })
                    break
                sleep(0.06)
            if not taken:
                # Could be unique/quest-limit or lag; do not stall combat loop.
                res.setdefault('unconfirmed_slots', []).append({'slot': slot, 'entry': entry})

        return finish('looted' if res['items_taken'] else 'nothing_taken')
    except Exception as exc:
        return finish('loot_exception', error=repr(exc))
    finally:
        if opened:
            try:
                backend.rpc('bridge.release_loot', {'guid': tguid})
                sleep(0.05)
                backend.drain()
            except Exception:
                pass


def needs_consumables_resupply(state, self_guid, consumables_cfg, consumables_catalog):
    """Check whether carried food/drink counts are below resupply triggers."""
    from agent_wow_consumables import count_usable_consumables, is_mana_class

    if not isinstance(consumables_cfg, dict) or not consumables_cfg.get('enabled'):
        return False, {'enabled': False}
    resupply = consumables_cfg.get('resupply') or {}
    if not resupply.get('enabled'):
        return False, {'enabled': False}
    catalog = consumables_catalog or {}
    g = str(self_guid)
    me = (state or {}).get('self') or {}
    coinage = read_coinage(state, g)
    min_reserve = int(resupply.get('min_copper_reserve', 50000))
    food_count = count_usable_consumables(state, g, catalog, kind='food')
    food_min = int(resupply.get('food_min_trigger_count', 15))
    food_target = int(resupply.get('food_target_count', 40))
    need_food = food_count < food_min and food_target > food_count

    mana_user = is_mana_class(me)
    drink_count = count_usable_consumables(state, g, catalog, kind='drink') if mana_user else 0
    drink_min = int(resupply.get('drink_min_trigger_count', 15))
    drink_target = int(resupply.get('drink_target_count', 40))
    need_drink = mana_user and drink_count < drink_min and drink_target > drink_count

    has_funds = (coinage is None) or (coinage >= min_reserve)
    needed = bool(has_funds and (need_food or need_drink))
    return needed, {
        'enabled': True,
        'need_food': need_food,
        'need_drink': need_drink,
        'food_count': food_count,
        'food_target': food_target,
        'drink_count': drink_count,
        'drink_target': drink_target if mana_user else 0,
        'mana_class': mana_user,
        'has_funds': has_funds,
    }


def needs_town_service(
    state,
    self_guid,
    service_cfg,
    gray_prices,
    *,
    bags_full=False,
    white_trash_prices=None,
    explicit_sell_prices=None,
    consumables_cfg=None,
    consumables_catalog=None,
):
    """Decide whether an anchor->vendor sell/repair/resupply round-trip is warranted."""
    if not service_cfg:
        return False, {'reason': 'no_service_config'}
    g = str(self_guid)
    equipped = read_equipped_durability(state, g)
    min_dur = min_equipped_durability_ratio(equipped)
    repair_below = float(service_cfg.get('repair_below_ratio', 0.85))
    can_repair = bool(service_cfg.get('can_repair', True))
    need_repair = can_repair and min_dur < repair_below

    protected = set(consumables_catalog.keys()) if consumables_catalog else set()
    sellables = find_sellable_items(
        state, g, gray_prices,
        extra_prices=service_cfg.get('extra_sell_prices'),
        white_trash_prices=white_trash_prices,
        explicit_sell_prices=explicit_sell_prices,
        protected_entries=protected,
        respect_quests=bool(service_cfg.get('respect_quests', True)),
    )
    min_stacks = int(service_cfg.get('sell_min_stacks', 1))
    need_sell = (len(sellables) >= min_stacks) or (bool(bags_full) and len(sellables) > 0)
    need_resupply, resupply_detail = needs_consumables_resupply(state, g, consumables_cfg, consumables_catalog)
    carried, total_slots = carried_item_slots(state, g)
    used_slots = len(carried)
    detail = {
        'need_repair': need_repair,
        'need_sell': need_sell,
        'need_resupply': need_resupply,
        'resupply': resupply_detail,
        'min_durability_ratio': round(min_dur, 4),
        'repair_below_ratio': repair_below,
        'sellable_stacks': len(sellables),
        'sellable_value_copper': sum(item['total_price'] for item in sellables),
        'bag_used_slots': used_slots,
        'bag_total_slots': total_slots,
        'bags_full': bool(bags_full),
    }
    return (need_repair or need_sell or need_resupply), detail


def _walk_town_path(
    backend,
    path_xyz,
    dest_xyz,
    *,
    self_guid,
    phase,
    assess_path_fn=None,
    record_move_fn=None,
    run_id='town',
    clock=time.monotonic,
):
    """Walk a validated Detour town path in 30-yard chunks; return (ok, traversed_pts, reason)."""
    here = list(backend.submitted_position[:3])
    traversed = [list(here)]
    if math.dist(here, dest_xyz[:3]) <= 0.15:
        return True, traversed, 'already_there'

    pts_dicts = [{'x': float(p[0]), 'y': float(p[1]), 'z': float(p[2])} for p in path_xyz]
    chunks = return_chunks(
        pts_dicts, here, dest_xyz[:3],
        max_segment=TOWN_MOVE_MAX_SEGMENT,
        max_total=TOWN_MOVE_MAX_TOTAL,
    )
    for chunk in chunks:
        state = backend.drain()
        if not _is_safe_idle(state, self_guid):
            return False, traversed, 'unsafe_before_town_chunk'
        here = list(backend.submitted_position[:3])
        if not _chunk_ok(chunk, here, max_segment=15.0, max_total=50.0):
            return False, traversed, 'town_chunk_invalid'
        if assess_path_fn is not None and not assess_path_fn(state, here, chunk):
            return False, traversed, 'town_path_live_blocker'
        reply = backend.rpc('bridge.follow_path', {'points': chunk, 'run': True})
        land = (reply.get('result') or {}).get('submittedPosition')
        if not land:
            return False, traversed, 'town_move_rejected'
        actual = list(land[:3])
        backend.submitted_position = actual
        if hasattr(backend, 'position_context') and backend.position_context is not None:
            backend.position_context.submitted(land, getattr(backend, 'cursor', 0), f'{run_id}_{phase}', clock())
        for pt in chunk:
            traversed.append([float(pt['x']), float(pt['y']), float(pt['z'])])
        traversed.append(list(actual))
        if record_move_fn is not None:
            record_move_fn({
                'phase': phase,
                'origin': here,
                'points': chunk,
                'actual': actual,
                'run': True,
                'cursor': getattr(backend, 'cursor', 0),
                'epoch': time.time(),
            })
        if math.dist(actual, [chunk[-1]['x'], chunk[-1]['y'], chunk[-1]['z']]) > 0.2:
            return False, traversed, 'town_partial_landing'
        state = backend.drain()
        if not _is_safe_idle(state, self_guid):
            return False, traversed, 'unsafe_after_town_chunk'
    return math.dist(backend.submitted_position[:3], dest_xyz[:3]) <= 0.2, traversed, 'arrived'


def _select_vendor_consumable_offer(offers, catalog, *, want_kind, player_level, class_id=None):
    """Pick the highest restoration-rate usable vendor offer matching want_kind ('food' or 'drink')."""
    from agent_wow_consumables import _class_allowed

    best = None
    best_key = None
    for off in offers:
        if off.get('extended', 0) != 0:
            continue
        if off.get('stock', -1) == 0:
            continue
        if off.get('price', 0) <= 0:
            continue
        entry = int(off['item'])
        meta = catalog.get(entry)
        if not meta:
            continue
        if int(meta.get('required_level') or 0) > int(player_level):
            continue
        if not _class_allowed(meta, class_id):
            continue
        kind = meta.get('kind')
        if want_kind == 'food':
            if kind not in ('food', 'both') or float(meta.get('hp_per_sec') or 0) <= 0:
                continue
            rate = float(meta['hp_per_sec'])
        elif want_kind == 'drink':
            if kind not in ('drink', 'both') or float(meta.get('mana_per_sec') or 0) <= 0:
                continue
            rate = float(meta['mana_per_sec'])
        else:
            continue
        key = (rate, int(meta.get('required_level') or 0), int(meta.get('item_level') or 0), -int(off['price']))
        if best_key is None or key > best_key:
            best_key = key
            best = dict(off, meta=meta)
    return best


def _buy_consumables_from_vendor(
    backend,
    vendor_guid,
    offers,
    *,
    self_guid,
    consumables_cfg,
    catalog,
    report,
    save_fn,
    clock=time.monotonic,
    sleep=time.sleep,
):
    """Buy highest-rate usable food (and drink for mana classes) up to target_count."""
    from agent_wow_consumables import count_usable_consumables, is_mana_class

    resupply = (consumables_cfg or {}).get('resupply') or {}
    g = str(self_guid)
    min_reserve = int(resupply.get('min_copper_reserve', 50000))
    reserve_slots = int(resupply.get('reserve_bag_slots', 4))
    purchases = report.setdefault('purchases', [])

    state = backend.drain()
    me = (state or {}).get('self') or {}
    lv = int(me.get('level') or 0)
    cid = int(me.get('class_id') or (((me.get('bytes0') or 0) >> 8) & 0xFF))
    plans = []
    food_target = int(resupply.get('food_target_count', 40))
    food_now = count_usable_consumables(state, g, catalog, kind='food')
    if food_target > food_now:
        plans.append(('food', food_target))
    if is_mana_class(me):
        drink_target = int(resupply.get('drink_target_count', 40))
        drink_now = count_usable_consumables(state, g, catalog, kind='drink')
        if drink_target > drink_now:
            plans.append(('drink', drink_target))

    warning = None
    for want_kind, target_count in plans:
        offer = _select_vendor_consumable_offer(offers, catalog, want_kind=want_kind, player_level=lv, class_id=cid)
        if not offer:
            warning = warning or f'no_vendor_{want_kind}_offer'
            continue
        buy_count = max(1, int(offer.get('buy_count') or 1))
        price = int(offer['price'])
        entry = int(offer['item'])
        stackable = max(1, int(offer['meta'].get('stackable') or 20))
        while True:
            state = backend.drain()
            if not _is_safe_idle(state, g):
                warning = 'unsafe_before_buy'
                break
            cur_count = count_usable_consumables(state, g, catalog, kind=want_kind)
            if cur_count >= target_count:
                break
            before_money = read_coinage(state, g)
            if before_money is None or (before_money - price) < min_reserve:
                warning = warning or 'buy_copper_reserve_reached'
                break
            carried, total_slots = carried_item_slots(state, g)
            free_slots = max(0, total_slots - len(carried))
            # Check if we have partial stack space for `entry` or free slots above reserve
            by_guid = {str(o.get('guid')): o for o in state.get('visible_objects', [])}
            partial_room = sum(
                max(0, stackable - int((by_guid.get(ig) or {}).get('stack_count') or 0))
                for _, _, ig in carried
                if (by_guid.get(ig) or {}).get('entry') == entry
            )
            if partial_room < buy_count and free_slots <= reserve_slots:
                warning = warning or 'buy_bag_reserve_reached'
                break

            baseline = int(getattr(backend, 'cursor', 0) or 0)
            row = {
                'kind': want_kind,
                'item': entry,
                'name': offer['meta'].get('name', str(entry)),
                'vendor_slot': offer['slot'],
                'buy_count': buy_count,
                'price': price,
                'money_before': before_money,
                'count_before': cur_count,
                'dispatched': True,
            }
            purchases.append(row)
            save_fn()
            reply = backend.rpc('bridge.buy_item', {
                'vendorGuid': str(vendor_guid),
                'item': entry,
                'vendorSlot': int(offer['slot']),
                'count': 1,
            })
            row['reply'] = reply
            if isinstance(reply, dict) and 'error' in reply:
                row['confirmed'] = False
                warning = 'buy_rpc_rejected'
                break

            buy_deadline = clock() + 4.0
            confirmed = False
            failed_pkt = False
            while clock() < buy_deadline:
                sleep(0.12)
                state = backend.drain()
                pkt_ok = False
                for ev in state.get('event_log', []):
                    seq = int(ev.get('sequence') or 0)
                    if seq <= baseline:
                        continue
                    op = ev.get('opcode')
                    if op in (0x1A5, 0x112):
                        failed_pkt = True
                        break
                    if op == 0x1A4 and ev.get('payload_base64'):
                        data = base64.b64decode(ev['payload_base64'])
                        if len(data) == 20:
                            vg, vs, _, cnt = struct.unpack('<QIiI', data)
                            if str(vg) == str(vendor_guid) and vs == int(offer['slot']) and cnt == 1:
                                pkt_ok = True
                if failed_pkt:
                    break
                after_money = read_coinage(state, g)
                after_count = count_usable_consumables(state, g, catalog, kind=want_kind)
                if pkt_ok and after_money == before_money - price and after_count >= cur_count + buy_count:
                    row.update(confirmed=True, money_after=after_money, count_after=after_count)
                    report['copper_spent'] += price
                    confirmed = True
                    break
            if not confirmed:
                row.update(confirmed=False, money_after=read_coinage(state, g), count_after=count_usable_consumables(state, g, catalog, kind=want_kind), failed_packet=failed_pkt)
                warning = 'buy_failed_packet' if failed_pkt else 'buy_unconfirmed_no_retry'
                break
            save_fn()
        if warning in ('unsafe_before_buy', 'buy_rpc_rejected', 'buy_failed_packet', 'buy_unconfirmed_no_retry'):
            break
    return warning


def run_town_service(
    backend,
    service_cfg,
    *,
    self_guid='9',
    anchor,
    gray_prices=None,
    white_trash_prices=None,
    explicit_sell_prices=None,
    consumables_cfg=None,
    consumables_catalog=None,
    assess_path_fn=None,
    record_move_fn=None,
    checkpoint_fn=None,
    clock=time.monotonic,
    sleep=time.sleep,
    force=False,
    force_resupply=False,
    bags_full=False,
    run_id='town',
):
    """Execute anchor -> vendor -> sell + repair -> optional supply_vendor resupply -> anchor."""
    t0 = clock()
    g = str(self_guid)
    prices = load_gray_prices() if gray_prices is None else gray_prices
    anchor_xyz = [float(v) for v in anchor[:3]]
    report = {
        'status': 'skipped',
        'vendor_entry': service_cfg.get('vendor_entry') if service_cfg else None,
        'vendor_name': service_cfg.get('vendor_name') if service_cfg else None,
        'sales': [],
        'repairs': [],
        'purchases': [],
        'copper_earned': 0,
        'copper_spent': 0,
        'returned_to_anchor': False,
        'elapsed_s': 0.0,
    }

    def save():
        if checkpoint_fn is not None:
            checkpoint_fn()

    def finish(status, **extra):
        report['status'] = status
        report['elapsed_s'] = round(max(0.0, clock() - t0), 2)
        report.update(extra)
        save()
        return report

    if not service_cfg:
        return finish('skipped_no_config')

    state = backend.drain()
    if not _is_safe_idle(state, g):
        return finish('skipped_unsafe_state')

    here = list(backend.submitted_position[:3])
    if math.dist(here, anchor_xyz) > 0.25:
        return finish('skipped_not_at_anchor', anchor_dist=round(math.dist(here, anchor_xyz), 3))

    needed, need_detail = needs_town_service(
        state, g, service_cfg, prices,
        bags_full=bags_full,
        white_trash_prices=white_trash_prices,
        explicit_sell_prices=explicit_sell_prices,
        consumables_cfg=consumables_cfg,
        consumables_catalog=consumables_catalog,
    )
    report['trigger'] = need_detail
    if not force and not force_resupply and not needed:
        return finish('skipped_not_needed', returned_to_anchor=True)

    money_start = read_coinage(state, g)
    eq_start = read_equipped_durability(state, g)
    report['money_before'] = money_start
    report['durability_before'] = round(min_equipped_durability_ratio(eq_start), 4)

    to_vendor = service_cfg.get('to_vendor') or []
    from_vendor = service_cfg.get('from_vendor') or []
    stand_point = service_cfg.get('stand_point') or (to_vendor[-1] if to_vendor else anchor_xyz)
    vendor_entry = int(service_cfg['vendor_entry'])

    traversed_out = [list(here)]
    reached_vendor = False
    active_back_path = from_vendor
    try:
        if to_vendor and math.dist(here, stand_point[:3]) > 0.15:
            ok_out, traversed_out, reason_out = _walk_town_path(
                backend, to_vendor, stand_point,
                self_guid=g, phase='town_to_vendor',
                assess_path_fn=assess_path_fn, record_move_fn=record_move_fn,
                run_id=run_id, clock=clock,
            )
            if not ok_out:
                return finish('aborted_walk_to_vendor', reason=reason_out)
        reached_vendor = True

        state = backend.drain()
        if not _is_safe_idle(state, g):
            return finish('aborted_unsafe_at_vendor')

        vendors = [o for o in state.get('visible_objects', []) if o.get('entry') == vendor_entry]
        if len(vendors) != 1:
            return finish('aborted_vendor_not_unique', visible_matches=len(vendors))
        vendor = vendors[0]
        vpos = ((vendor.get('movement') or {}).get('position_xyzo') or [])[:3]
        here = list(backend.submitted_position[:3])
        if len(vpos) < 3 or math.dist(here, vpos) > VENDOR_INTERACT_RADIUS:
            return finish('aborted_vendor_out_of_range', distance=round(math.dist(here, vpos), 2) if len(vpos) == 3 else None)
        report['vendor_guid'] = str(vendor['guid'])

        baseline = int(getattr(backend, 'cursor', 0) or 0)
        inv_reply = backend.rpc('bridge.vendor_inventory', {'guid': str(vendor['guid'])})
        if isinstance(inv_reply, dict) and 'error' in inv_reply:
            return finish('aborted_vendor_inventory_rejected', reply=inv_reply)

        inv_confirmed = False
        main_offers = []
        inv_deadline = clock() + 3.0
        while clock() < inv_deadline:
            sleep(0.1)
            state = backend.drain()
            if not _is_safe_idle(state, g):
                return finish('aborted_unsafe_waiting_vendor')
            for ev in reversed(state.get('event_log', [])):
                if ev.get('opcode') == 0x19f and int(ev.get('sequence') or 0) > baseline:
                    raw = base64.b64decode(ev['payload_base64'])
                    if len(raw) >= 9 and str(struct.unpack_from('<Q', raw)[0]) == str(vendor['guid']):
                        try:
                            _, main_offers = parse_vendor_inventory(raw)
                        except ValueError:
                            main_offers = []
                        inv_confirmed = True
                        break
            if inv_confirmed:
                break
        if not inv_confirmed:
            return finish('aborted_vendor_inventory_unconfirmed')

        # 1. Sell verified gray junk (+ white trash / stage extras / explicit cleanup) FIRST to earn copper & free slots.
        protected = set(consumables_catalog.keys()) if consumables_catalog else set()
        sell_items = find_sellable_items(
            state, g, prices,
            extra_prices=service_cfg.get('extra_sell_prices'),
            white_trash_prices=white_trash_prices,
            explicit_sell_prices=explicit_sell_prices,
            protected_entries=protected,
            respect_quests=bool(service_cfg.get('respect_quests', True)),
        )
        report['sell_candidates'] = len(sell_items)
        sell_stopped_reason = None
        for item in sell_items:
            state = backend.drain()
            if not _is_safe_idle(state, g):
                sell_stopped_reason = 'unsafe_before_sell'
                break
            before_money = read_coinage(state, g)
            if before_money is None:
                sell_stopped_reason = 'coinage_unknown'
                break
            row = {
                'item_guid': item['guid'],
                'entry': item['entry'],
                'count': item['count'],
                'price_each': item['price_each'],
                'money_before': before_money,
                'dispatched': True,
            }
            report['sales'].append(row)
            save()  # Persist intent before dispatch; never blindly retry a sale.
            reply = backend.rpc('bridge.sell_item', {
                'vendorGuid': str(vendor['guid']),
                'itemGuid': item['guid'],
                'count': item['count'],
            })
            row['reply'] = reply
            if isinstance(reply, dict) and 'error' in reply:
                row['confirmed'] = False
                sell_stopped_reason = 'sell_rpc_rejected'
                break
            expected_money = before_money + item['total_price']
            sell_deadline = clock() + 4.0
            confirmed = False
            while clock() < sell_deadline:
                sleep(0.15)
                state = backend.drain()
                carried_guids = {r[2] for r in carried_item_slots(state, g)[0]}
                after_money = read_coinage(state, g)
                if item['guid'] not in carried_guids and after_money == expected_money:
                    row.update(confirmed=True, money_after=after_money)
                    report['copper_earned'] += item['total_price']
                    confirmed = True
                    break
            if not confirmed:
                row.update(confirmed=False, money_after=read_coinage(state, g))
                sell_stopped_reason = 'sell_unconfirmed_no_retry'
                break
            save()
        if sell_stopped_reason:
            report['sell_warning'] = sell_stopped_reason

        # 2. Repair damaged equipped gear (most damaged first; graceful stop if coins run short).
        repair_stopped_reason = None
        if service_cfg.get('can_repair', True):
            state = backend.drain()
            damaged = [
                eq for eq in read_equipped_durability(state, g)
                if eq['maximum_transmitted'] and 0 <= eq['durability'] < eq['max_durability']
            ]
            damaged.sort(key=lambda eq: (eq['ratio'], eq['slot']))
            for eq in damaged:
                state = backend.drain()
                if not _is_safe_idle(state, g):
                    repair_stopped_reason = 'unsafe_before_repair'
                    break
                before_money = read_coinage(state, g)
                if before_money is None or before_money <= 0:
                    repair_stopped_reason = 'insufficient_funds'
                    break
                row = {
                    'slot': eq['slot'],
                    'item_guid': eq['guid'],
                    'entry': eq['entry'],
                    'durability_before': eq['durability'],
                    'max_durability': eq['max_durability'],
                    'money_before': before_money,
                    'dispatched': True,
                }
                report['repairs'].append(row)
                save()
                reply = backend.rpc('bridge.repair_item', {
                    'vendorGuid': str(vendor['guid']),
                    'itemGuid': eq['guid'],
                })
                row['reply'] = reply
                if isinstance(reply, dict) and 'error' in reply:
                    row['confirmed'] = False
                    repair_stopped_reason = 'repair_rpc_rejected'
                    break
                rep_deadline = clock() + 3.0
                confirmed = False
                while clock() < rep_deadline:
                    sleep(0.15)
                    state = backend.drain()
                    cur_eq = next((x for x in read_equipped_durability(state, g) if x['guid'] == eq['guid']), None)
                    after_money = read_coinage(state, g)
                    if cur_eq and cur_eq['current_transmitted'] and cur_eq['durability'] == eq['max_durability']:
                        cost = max(0, before_money - after_money) if after_money is not None else 0
                        row.update(confirmed=True, durability_after=cur_eq['durability'], money_after=after_money, cost=cost)
                        report['copper_spent'] += cost
                        confirmed = True
                        break
                if not confirmed:
                    # AzerothCore Player::DurabilityRepair returns silently when !HasEnoughMoney(costs).
                    row.update(confirmed=False, money_after=read_coinage(state, g), reason='unconfirmed_or_insufficient_funds')
                    repair_stopped_reason = 'unconfirmed_or_insufficient_funds'
                    break
                save()
        if repair_stopped_reason:
            report['repair_warning'] = repair_stopped_reason

        # 3. Optional consumables resupply (same vendor or dedicated supply_vendor).
        resupply_warning = None
        state = backend.drain()
        need_resup_now, _ = needs_consumables_resupply(state, g, consumables_cfg, consumables_catalog)
        if (need_resup_now or force_resupply) and consumables_cfg and consumables_cfg.get('enabled') and consumables_catalog:
            sup_cfg = service_cfg.get('supply_vendor')
            sup_vendor_guid = str(vendor['guid'])
            sup_offers = main_offers
            if sup_cfg and int(sup_cfg.get('vendor_entry') or 0) != vendor_entry:
                sup_entry = int(sup_cfg['vendor_entry'])
                sup_to = sup_cfg.get('to_supply_vendor') or []
                sup_from = sup_cfg.get('from_supply_vendor') or []
                sup_stand = sup_cfg.get('stand_point') or (sup_to[-1] if sup_to else anchor_xyz)
                ok_sup, sup_trav, reason_sup = _walk_town_path(
                    backend, sup_to, sup_stand,
                    self_guid=g, phase='town_to_supply_vendor',
                    assess_path_fn=assess_path_fn, record_move_fn=record_move_fn,
                    run_id=run_id, clock=clock,
                )
                traversed_out.extend(sup_trav[1:])
                if ok_sup:
                    active_back_path = sup_from or list(reversed(traversed_out))
                    state = backend.drain()
                    sv_list = [o for o in state.get('visible_objects', []) if o.get('entry') == sup_entry]
                    if len(sv_list) == 1:
                        sv = sv_list[0]
                        svpos = ((sv.get('movement') or {}).get('position_xyzo') or [])[:3]
                        if len(svpos) == 3 and math.dist(backend.submitted_position[:3], svpos) <= VENDOR_INTERACT_RADIUS:
                            sup_vendor_guid = str(sv['guid'])
                            report['supply_vendor_guid'] = sup_vendor_guid
                            report['supply_vendor_name'] = sup_cfg.get('vendor_name')
                            sbase = int(getattr(backend, 'cursor', 0) or 0)
                            srep = backend.rpc('bridge.vendor_inventory', {'guid': sup_vendor_guid})
                            if isinstance(srep, dict) and 'error' in srep:
                                resupply_warning = 'supply_vendor_inventory_rejected'
                            else:
                                sup_offers = []
                                sdead = clock() + 3.0
                                while clock() < sdead:
                                    sleep(0.1)
                                    state = backend.drain()
                                    if not _is_safe_idle(state, g):
                                        resupply_warning = 'unsafe_waiting_supply_vendor'
                                        break
                                    for ev in reversed(state.get('event_log', [])):
                                        if ev.get('opcode') == 0x19f and int(ev.get('sequence') or 0) > sbase:
                                            raw = base64.b64decode(ev['payload_base64'])
                                            if len(raw) >= 9 and str(struct.unpack_from('<Q', raw)[0]) == sup_vendor_guid:
                                                _, sup_offers = parse_vendor_inventory(raw)
                                                break
                                    if sup_offers:
                                        break
                                if not sup_offers and not resupply_warning:
                                    resupply_warning = 'supply_vendor_inventory_unconfirmed'
                        else:
                            resupply_warning = 'supply_vendor_out_of_range'
                    else:
                        resupply_warning = f'supply_vendor_not_unique:{len(sv_list)}'
                else:
                    resupply_warning = f'aborted_walk_to_supply_vendor:{reason_sup}'
            if not resupply_warning and sup_offers:
                resupply_warning = _buy_consumables_from_vendor(
                    backend, sup_vendor_guid, sup_offers,
                    self_guid=g, consumables_cfg=consumables_cfg,
                    catalog=consumables_catalog, report=report,
                    save_fn=save, clock=clock, sleep=sleep,
                )
        if resupply_warning:
            report['resupply_warning'] = resupply_warning

        state = backend.drain()
        report['money_after'] = read_coinage(state, g)
        report['durability_after'] = round(min_equipped_durability_ratio(read_equipped_durability(state, g)), 4)
        status = 'completed' if (not sell_stopped_reason and not repair_stopped_reason and not resupply_warning) else 'completed_with_warnings'
        return finish(status)
    finally:
        # Always walk back to anchor if we moved away and are alive & out of combat.
        try:
            here_now = list(backend.submitted_position[:3])
            if math.dist(here_now, anchor_xyz) <= 0.15:
                report['returned_to_anchor'] = True
            else:
                back_path = active_back_path if (reached_vendor and active_back_path) else list(reversed(traversed_out))
                ok_back, _, reason_back = _walk_town_path(
                    backend, back_path, anchor_xyz,
                    self_guid=g, phase='town_from_vendor',
                    assess_path_fn=assess_path_fn, record_move_fn=record_move_fn,
                    run_id=run_id, clock=clock,
                )
                report['returned_to_anchor'] = bool(ok_back)
                if not ok_back:
                    report['return_warning'] = reason_back
            report['elapsed_s'] = round(max(0.0, clock() - t0), 2)
            save()
        except Exception as exc:
            report['return_warning'] = repr(exc)
            save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path, help='Versioned stage JSON containing town_service')
    parser.add_argument('run_id', help='Unique run identifier for report/capture artifacts')
    parser.add_argument('--char-guid', default=None)
    parser.add_argument('--force', action='store_true', help='Visit vendor even if below sell/repair thresholds')
    parser.add_argument('--resupply', action='store_true', help='Force consumables resupply visit')
    parser.add_argument('--sell-all-non-protected', action='store_true',
                        help='One-shot cleanup: sell all SellPrice>0 bag items except Hearthstone and usable consumables')
    args = parser.parse_args()

    if os.name == 'nt':
        parser.error('standalone town_service must run inside WoWLab WSL')

    plan_path = args.plan if args.plan.is_file() else (ROOT / args.plan)
    spec = json.loads(plan_path.read_text(encoding='utf-8'))
    service_cfg = spec.get('town_service')
    if not service_cfg:
        raise SystemExit(f'stage {plan_path} has no town_service block')
    anchor = (spec.get('base') or {}).get('login_anchor') or spec.get('login_anchor')
    char_guid = str(args.char_guid or spec.get('char_guid') or '9')

    report_path = ROOT / f'results/pure_network/town_service_{args.run_id}.json'
    if report_path.exists():
        raise SystemExit(f'report already exists: {report_path}')

    # Pre-run DB & process ownership check (same discipline as leveling_rectangle.py start).
    win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
    db_gate = r'C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py'
    db = json.loads(subprocess.check_output([win_py, '-B', db_gate, '--char-guid', char_guid], text=True, timeout=15))
    ps = subprocess.check_output(['ps', '-eo', 'args'], text=True)
    if (db['online'] or (int(db['flags']) & ~32) or db['health'] <= 0
            or math.dist(db['position'][:3], anchor[:3]) > 0.25
            or 'agent-wow-cli' in ps or 'netprobe_idle.py _hold' in ps
            or 'leveling_rectangle.py _worker' in ps):
        raise SystemExit(f'unsafe preflight for town_service: db={db}')

    os.environ.setdefault('AGENT_WOW_CLI', '/home/wowlab/wow-research/agent-wow-cli-local18')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ID', '1')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ADDRESS', '127.0.0.1:8085')
    os.environ.setdefault('AGENT_WOW_MMAPS', '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')

    import agent_wow_session as session
    from agent_wow_exit_recovery import finish_session
    from agent_wow_field_guard import assess
    from agent_wow_surface_plan import hostile_entries_from_rows, load_world_rows

    bridge_dir = Path(os.environ.get('AGENT_WOW_BRIDGE_DIR', '/home/wowlab/wow-research/spellcapture18-session2'))
    if (bridge_dir / 'config.yaml').is_file():
        session.folder = bridge_dir
        session.ensure_bridge_module = lambda: None

    world_rows = load_world_rows(spec.get('world_rows_file'))
    hostile = hostile_entries_from_rows(world_rows)
    gray_prices = load_gray_prices(spec.get('gray_price_file'))
    white_trash_prices = load_white_trash_prices(spec.get('white_vendor_trash_file')) if spec.get('white_vendor_trash_file') else None
    from agent_wow_consumables import load_consumables_catalog, resolve_consumables_config
    consumables_cfg = resolve_consumables_config(spec.get('consumables'))
    if args.resupply:
        consumables_cfg['enabled'] = True
        consumables_cfg.setdefault('resupply', {})['enabled'] = True
    consumables_catalog = load_consumables_catalog(spec.get('consumables_catalog_file'))

    explicit_sell_prices = None
    if args.sell_all_non_protected:
        # Query read-only SellPrice for currently carried bag entries of char_guid from local DB
        q_code = (
            "import json,os,subprocess,sys; sys.path.insert(0,'scripts');"
            "from leveling_run import MYSQL,database_settings;"
            "from xp_targets import database_settings as ws;"
            "h,p,u,pw,cdb=database_settings(); wdb=ws()[4];"
            f"sql=f'SELECT DISTINCT ii.itemEntry,t.SellPrice FROM `{{cdb}}`.character_inventory ci "
            f"JOIN `{{cdb}}`.item_instance ii ON ci.item=ii.guid "
            f"JOIN `{{wdb}}`.item_template t ON t.entry=ii.itemEntry "
            f"WHERE ci.guid={int(char_guid)} AND NOT (ci.bag=0 AND ci.slot<23) AND t.SellPrice>0;';"
            "out=subprocess.check_output([MYSQL,'-h',h,'-P',p,'-u',u,'-N','-B','-e',sql],env=dict(os.environ,MYSQL_PWD=pw),text=True);"
            "print(json.dumps({int(l.split()[0]):int(l.split()[1]) for l in out.splitlines() if l.strip()}))"
        )
        raw_sell = subprocess.check_output(
            [win_py, '-B', '-c', q_code],
            cwd=str(ROOT),
            text=True,
            timeout=20,
        )
        explicit_sell_prices = {int(k): int(v) for k, v in json.loads(raw_sell).items()}

    b = session.PureNetworkBackend(args.run_id, self_guid=char_guid)
    report = {
        'run_id': args.run_id,
        'stage_id': spec.get('stage_id'),
        'char_guid': char_guid,
        'started_at': time.time(),
        'db_before': db,
        'moves': [],
    }

    def save(*_):
        tmp = report_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(report_path)

    def assess_path(state, here, chunk):
        aa = {x['guid'] for x in active_attackers(state, char_guid)}
        risks = [x for x in assess(state, here, chunk, None, hostile, b.stream_now(), aa) if x['blocked']]
        return not risks

    try:
        b.open()
        st = b.drain()
        me = st['self']
        if not _is_safe_idle(st, char_guid):
            raise RuntimeError(f'unsafe initial live state: {me}')
        svc = run_town_service(
            b, service_cfg,
            self_guid=char_guid, anchor=anchor, gray_prices=gray_prices,
            white_trash_prices=white_trash_prices,
            explicit_sell_prices=explicit_sell_prices,
            consumables_cfg=consumables_cfg,
            consumables_catalog=consumables_catalog,
            assess_path_fn=assess_path,
            record_move_fn=report['moves'].append,
            checkpoint_fn=save,
            force=args.force,
            force_resupply=args.resupply,
            run_id=args.run_id,
        )
        report['town_service'] = svc
        if not svc.get('returned_to_anchor') or math.dist(b.submitted_position[:3], anchor[:3]) > 0.2:
            raise RuntimeError(f"did not return cleanly to anchor: {svc.get('return_warning')}")

        # Wait full HP and safe65 at anchor before logout.
        heal_until = time.monotonic() + 60.0
        while time.monotonic() < heal_until:
            me = b.drain()['self']
            if me['health'] >= me['max_health'] and me['in_combat'] is False and not me['ghost']:
                break
            time.sleep(1.0)
        safe_until = time.monotonic() + 65.0
        while time.monotonic() < safe_until:
            me = b.drain()['self']
            if me['health'] != me['max_health'] or me['ghost'] or me['in_combat'] is not False:
                raise RuntimeError(f'safe65 broken: {me}')
            time.sleep(2.0)
        report['safe65'] = True
        report['status'] = svc.get('status')
    except Exception as exc:
        report['status'] = 'failed'
        report['error'] = repr(exc)
    finally:
        finish_session(b, report=report, hold_ownership=True, finish_budget_seconds=0, checkpoint=save)
        report['finished_at'] = time.time()
        save()

    print(json.dumps({
        k: report.get(k) for k in ('run_id', 'status', 'error', 'safe65', 'town_service')
    }, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report.get('safe65') and not report.get('error') else 1)


if __name__ == '__main__':
    main()
