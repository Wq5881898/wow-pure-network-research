"""Single-session reusable Orgrimmar / Razor Hill hub runner: bind Hearthstone + collect mail + warrior train + riding (33388) + buy & learn Orc wolf mount.

Strictly verified against local AzerothCore 3.3.5a source & SQL:
- Bind Hearthstone: CMSG_BINDER_ACTIVATE (0x1B5, uint64 npcGUID) -> NPCHandler.cpp:294-335
  -> casts bind spell 3286 -> SMSG_BINDPOINTUPDATE (0x155) + SMSG_PLAYERBOUND (0x158) + SMSG_TRAINER_BUY_SUCCEEDED (0x1B3)
- Apprentice Riding (33388, 4g): 4752 Kildar via CMSG_TRAINER_LIST (0x1B0) + CMSG_TRAINER_BUY_SPELL (0x1B2)
- 60% Orc Wolf Mounts (1g): 3362 Ogunaro Wolfrunner sells 1132/5665/5668/46099 via CMSG_LIST_INVENTORY (0x19E) + CMSG_BUY_ITEM (0x1A2)
  -> learned via CMSG_USE_ITEM (0x0AB, spell 55884) -> SMSG_LEARNED_SPELL (0x12B)
- Safe mail pickup: reuses mail_equip_once.py (CLS-04 cod==0 guard).
- Verified Detour corridors: routes automatically via Dijkstra over data/towns/orgrimmar_milestones.json (or razorhill_milestones.json).

Honors exclusive owner lock, independent DB + ps preflight, out-of-combat guards, and finish_session teardown.
"""
import argparse
import base64
import heapq
import json
import math
import os
import struct
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows import
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_exit_recovery import finish_session
from agent_wow_mount import dismount_if_mounted, extract_known_spells_from_state
from agent_wow_session import PureNetworkBackend
from agent_wow_town_service import carried_item_slots, parse_vendor_inventory, read_coinage
from city_milestone_runner import _preflight_db_and_ps, train_all_at_npc
from corpse_recovery_run import configure_session_env, follow_detour_corridor
from mail_equip_once import (
    filter_safe_mails,
    request_mail_list,
    take_mail_item_verified,
    take_mail_money_verified,
)
from repair_equipped_once import snapshot
from train_warrior_once import buy_spell_verified, request_list, safe
from use_hearthstone_once import (
    OP_BINDPOINTUPDATE,
    OP_PLAYERBOUND,
    decode_bindpoint_update,
    decode_player_bound,
)

BIND_SPELL_ID = 3286
APPRENTICE_RIDING_SPELL = 33388  # 60% riding (lv20, 4g = 40000c)
JOURNEYMAN_RIDING_SPELL = 33391  # 100% riding (lv40, 50g = 500000c)

# Verified against AzerothCore item_template.sql & npc_vendor.sql (3362 Ogunaro Wolfrunner)
MOUNT_ITEM_TO_SPELL = {
    1132: 580,     # Horn of the Timber Wolf (60%, 1g)
    5665: 6653,    # Horn of the Dire Wolf (60%, 1g)
    5668: 6654,    # Horn of the Brown Wolf (60%, 1g)
    46099: 64658,  # Horn of the Black Wolf (60%, 1g)
    18796: 23250,  # Horn of the Swift Brown Wolf (100%, 10g)
    18797: 23251,  # Horn of the Swift Timber Wolf (100%, 10g)
    18798: 23252,  # Horn of the Swift Gray Wolf (100%, 10g)
}

LV20_MOUNT_SPELLS = frozenset({580, 6653, 6654, 64658})
LV40_MOUNT_SPELLS = frozenset({23250, 23251, 23252})

RIDING_RESERVE_COPPER = {
    APPRENTICE_RIDING_SPELL: 40000,
    JOURNEYMAN_RIDING_SPELL: 500000,
}

MOUNT_RESERVE_COPPER = {
    1132: 10000,
    5665: 10000,
    5668: 10000,
    46099: 10000,
    18796: 100000,
    18797: 100000,
    18798: 100000,
}

# Logical NPC role -> anchor key mapping across Orgrimmar & Razor Hill milestone files
DEFAULT_NPC_TO_ANCHOR = {
    'innkeeper': 'innkeeper_stand',
    'inn_mailbox': 'inn_mailbox_stand',
    'mailbox': 'mailbox_stand',
    'warrior_trainer': 'grezz_stand',
    'riding_trainer': 'kildar_stand',
    'mount_vendor': 'ogunaro_stand',
    'vendor': 'vendor_stand',
    'food_vendor': 'grimtak_stand',
    'repair_vendor': 'wuark_stand',
}


def resolve_npc_anchor(milestones, npc_key):
    """Map logical NPC role (e.g. 'warrior_trainer', 'innkeeper') to its stand anchor key."""
    anchors = milestones.get('anchors') or {}
    if npc_key in anchors:
        return npc_key
    mapped = DEFAULT_NPC_TO_ANCHOR.get(npc_key)
    if mapped and mapped in anchors:
        return mapped
    if npc_key == 'warrior_trainer' and 'tarshaw_stand' in anchors:
        return 'tarshaw_stand'
    # Fallback: closest anchor to NPC position
    npc_info = (milestones.get('npcs') or {}).get(npc_key)
    if npc_info and npc_info.get('position') and anchors:
        npc_pos = npc_info['position'][:3]
        best = min(anchors.items(), key=lambda kv: math.dist(kv[1][:3], npc_pos))
        if math.dist(best[1][:3], npc_pos) <= 5.0:
            return best[0]
    raise KeyError(f'unable to resolve stand anchor for npc={npc_key!r}')


def _path_length(pts):
    return sum(math.dist(pts[i][:3], pts[i + 1][:3]) for i in range(max(0, len(pts) - 1)))


def build_corridor_graph(milestones, *, endpoint_tol=1.5):
    """Build directed weighted graph {anchor_u: [(anchor_v, corridor_name, length_yd), ...]}."""
    anchors = milestones.get('anchors') or {}
    corridors = milestones.get('verified_corridors') or {}
    graph = {name: [] for name in anchors}

    def _match_anchor(pt):
        best_name, best_d = None, float('inf')
        for name, apos in anchors.items():
            d = math.dist(pt[:3], apos[:3])
            if d < best_d:
                best_name, best_d = name, d
        return best_name if best_d <= endpoint_tol else None

    for cname, pts in corridors.items():
        if not pts or len(pts) < 2:
            continue
        u = _match_anchor(pts[0])
        v = _match_anchor(pts[-1])
        if u and v and u != v:
            graph[u].append((v, cname, _path_length(pts)))
    return graph


def find_nearest_anchor(milestones, pos, *, max_dist=12.0):
    """Find closest milestone anchor to current 3D position within max_dist."""
    anchors = milestones.get('anchors') or {}
    best_name, best_d = None, float('inf')
    for name, apos in anchors.items():
        d = math.dist(pos[:3], apos[:3])
        if d < best_d:
            best_name, best_d = name, d
    if best_name is None or best_d > float(max_dist):
        raise RuntimeError(
            f'position {list(pos[:3])} is {best_d:.2f}yd from nearest anchor {best_name!r} (> {max_dist}yd)'
        )
    return best_name, round(best_d, 3)


def plan_corridor_route(milestones, start_anchor, goal_anchor):
    """Return ordered list of verified corridor names from start_anchor to goal_anchor via Dijkstra."""
    if start_anchor == goal_anchor:
        return []
    graph = build_corridor_graph(milestones)
    if start_anchor not in graph or goal_anchor not in graph:
        raise KeyError(f'unknown anchor in route: {start_anchor!r} -> {goal_anchor!r}')
    pq = [(0.0, start_anchor, [])]
    best = {start_anchor: 0.0}
    while pq:
        cost, node, legs = heapq.heappop(pq)
        if node == goal_anchor:
            return legs
        if cost > best.get(node, float('inf')) + 1e-6:
            continue
        for nxt, cname, weight in graph.get(node, ()):
            nc = cost + weight
            if nc < best.get(nxt, float('inf')) - 1e-6:
                best[nxt] = nc
                heapq.heappush(pq, (nc, nxt, legs + [cname]))
    raise RuntimeError(f'no verified corridor route from {start_anchor!r} to {goal_anchor!r}')


def walk_between_anchors(backend, milestones, current_anchor, goal_anchor, *, report_legs, save_fn, follow_fn=follow_detour_corridor):
    """Traverse verified corridor chain from current_anchor to goal_anchor."""
    if current_anchor == goal_anchor:
        return goal_anchor
    legs = plan_corridor_route(milestones, current_anchor, goal_anchor)
    corridors = milestones['verified_corridors']
    for cname in legs:
        pts = corridors[cname]
        moves, landed = follow_fn(
            backend, pts, phase=f'hub_{cname}', require_alive=True, save_fn=save_fn,
        )
        report_legs.append({'corridor': cname, 'chunks': len(moves), 'landed': landed})
        save_fn()
    return goal_anchor


def _find_unique_npc(state, entry, *, label='npc'):
    matches = [o for o in (state or {}).get('visible_objects', []) if int(o.get('entry') or 0) == int(entry)]
    if not matches:
        raise RuntimeError(f'{label} entry={entry} not visible in worldstate')
    if len(matches) > 1:
        raise RuntimeError(f'{label} entry={entry} not unique in view: {len(matches)}')
    return matches[0]


def _find_carried_entry(state, self_guid, entry):
    g = str(self_guid)
    slots, _ = carried_item_slots(state, g)
    by_guid = {str(o.get('guid')): o for o in (state or {}).get('visible_objects', [])}
    for bag, slot, item_guid in slots:
        obj = by_guid.get(str(item_guid))
        if obj and int(obj.get('entry') or 0) == int(entry):
            return {'bag': int(bag), 'slot': int(slot), 'item_guid': str(item_guid), 'entry': int(entry)}
    return None


def bind_hearthstone_at_innkeeper(
    backend,
    char_guid,
    innkeeper_entry,
    *,
    timeout=8.0,
    save_fn=None,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
):
    """Send CMSG_BINDER_ACTIVATE (0x1B5) to innkeeper and confirm via 0x155 / 0x158 / 0x1B3(3286)."""
    state = safe(backend, char_guid)
    npc = _find_unique_npc(state, innkeeper_entry, label='innkeeper')
    npc_guid = str(npc['guid'])
    baseline = int(getattr(backend, 'cursor', 0) or 0)

    reply = backend.rpc('bridge.bind_innkeeper', {'guid': npc_guid})
    if isinstance(reply, dict) and 'error' in reply:
        raise RuntimeError(f'bridge.bind_innkeeper rejected: {reply}')

    bindpoint = None
    player_bound = None
    trainer_buy_3286 = False
    deadline = clock_fn() + float(timeout)
    while clock_fn() < deadline:
        sleep_fn(0.15)
        st = safe(backend, char_guid)
        for ev in st.get('event_log') or ():
            seq = int(ev.get('sequence') or 0)
            if seq <= baseline:
                continue
            op = ev.get('opcode')
            raw_b64 = ev.get('payload_base64')
            if not raw_b64:
                continue
            try:
                raw = base64.b64decode(raw_b64)
            except Exception:
                continue
            if op == OP_BINDPOINTUPDATE and len(raw) == 20:
                bindpoint = decode_bindpoint_update(raw)
            elif op == OP_PLAYERBOUND and len(raw) == 12:
                pb = decode_player_bound(raw)
                if pb['caster_guid'] == npc_guid:
                    player_bound = pb
            elif op == 0x1B3 and len(raw) == 12:
                g_u64, sp = struct.unpack('<QI', raw)
                if str(g_u64) == npc_guid and sp == BIND_SPELL_ID:
                    trainer_buy_3286 = True
        if bindpoint is not None or player_bound is not None or trainer_buy_3286:
            # Give one short beat for companion packets (0x155 + 0x158 + 0x1B3) to arrive together.
            if bindpoint is not None and (player_bound is not None or trainer_buy_3286):
                break
            if trainer_buy_3286 and bindpoint is None and clock_fn() >= deadline - float(timeout) + 0.6:
                break

    if bindpoint is None and player_bound is None and not trainer_buy_3286:
        raise RuntimeError(
            f'innkeeper bind unconfirmed for entry={innkeeper_entry} guid={npc_guid} '
            '(expected 0x155 SMSG_BINDPOINTUPDATE, 0x158 SMSG_PLAYERBOUND, or 0x1B3 spell=3286)'
        )
    res = {
        'status': 'bound_verified',
        'innkeeper_entry': int(innkeeper_entry),
        'innkeeper_guid': npc_guid,
        'bindpoint': bindpoint,
        'player_bound': player_bound,
        'trainer_buy_3286_ack': trainer_buy_3286,
    }
    if save_fn is not None:
        save_fn()
    return res


def learn_riding_skill_at_trainer(
    backend,
    char_guid,
    trainer_entry,
    *,
    riding_spell=APPRENTICE_RIDING_SPELL,
    reserve_copper=0,
    report,
    save_fn,
    request_list_fn=request_list,
    buy_spell_fn=buy_spell_verified,
):
    """Learn specified riding spell (default 33388 Apprentice Riding) at Kildar (4752) if not already known."""
    state = safe(backend, char_guid)
    known = extract_known_spells_from_state(state)
    if int(riding_spell) in known:
        return {'status': 'already_known', 'spell': int(riding_spell), 'trainer_entry': int(trainer_entry)}

    npc = _find_unique_npc(state, trainer_entry, label='riding_trainer')
    tguid = str(npc['guid'])
    listing = request_list_fn(backend, tguid)
    row = next((r for r in (listing.get('spells') or ()) if int(r.get('spell') or 0) == int(riding_spell)), None)
    if row is None:
        raise RuntimeError(f'riding spell {riding_spell} not listed by trainer entry={trainer_entry}')
    usable = int(row.get('usable', -1))
    if usable == 2:
        return {'status': 'already_known_by_trainer', 'spell': int(riding_spell), 'trainer_entry': int(trainer_entry)}
    if usable != 0:
        raise RuntimeError(f'riding spell {riding_spell} not trainable (usable={usable}, row={row})')

    money = read_coinage(safe(backend, char_guid), char_guid)
    cost = int(row.get('cost') or 0)
    if money is None or money - cost < int(reserve_copper):
        raise RuntimeError(
            f'insufficient copper for riding spell {riding_spell}: have={money}, cost={cost}, reserve={reserve_copper}'
        )
    buy_spell_fn(backend, tguid, row, self_guid=char_guid, report=report, save=save_fn)
    return {
        'status': 'learned_verified',
        'spell': int(riding_spell),
        'cost_copper': cost,
        'trainer_entry': int(trainer_entry),
        'trainer_guid': tguid,
    }


def buy_and_learn_mount_at_vendor(
    backend,
    char_guid,
    vendor_entry,
    *,
    mount_item_entry=1132,
    reserve_copper=0,
    skip_if_any_tier_mount_known=True,
    timeout=8.0,
    save_fn=None,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
):
    """Buy mount item from vendor (3362 Ogunaro) if not carried, then learn via bridge.use_food (spell 55884)."""
    entry = int(mount_item_entry)
    if entry not in MOUNT_ITEM_TO_SPELL:
        raise ValueError(f'mount item entry={entry} not in reviewed Orc mount table {sorted(MOUNT_ITEM_TO_SPELL)}')
    target_spell = MOUNT_ITEM_TO_SPELL[entry]

    state = safe(backend, char_guid)
    known = extract_known_spells_from_state(state)
    if target_spell in known:
        return {'status': 'already_known', 'mount_item': entry, 'mount_spell': target_spell}
    if skip_if_any_tier_mount_known:
        tier = LV40_MOUNT_SPELLS if target_spell in LV40_MOUNT_SPELLS else LV20_MOUNT_SPELLS
        already = sorted(known & tier)
        if already:
            return {'status': 'already_known_same_tier', 'mount_item': entry, 'known_tier_spells': already}

    carried = _find_carried_entry(state, char_guid, entry)
    purchase_rec = None
    if carried is None:
        npc = _find_unique_npc(state, vendor_entry, label='mount_vendor')
        vguid = str(npc['guid'])
        inv_base = int(getattr(backend, 'cursor', 0) or 0)
        inv_reply = backend.rpc('bridge.vendor_inventory', {'guid': vguid})
        if isinstance(inv_reply, dict) and 'error' in inv_reply:
            raise RuntimeError(f'vendor_inventory rejected for mount vendor {vendor_entry}: {inv_reply}')

        offers = None
        inv_deadline = clock_fn() + float(timeout)
        while clock_fn() < inv_deadline:
            sleep_fn(0.15)
            st = safe(backend, char_guid)
            for ev in st.get('event_log') or ():
                if int(ev.get('sequence') or 0) <= inv_base or ev.get('opcode') != 0x19F:
                    continue
                raw_b64 = ev.get('payload_base64')
                if not raw_b64:
                    continue
                vg, rows = parse_vendor_inventory(base64.b64decode(raw_b64))
                if vg == vguid:
                    offers = rows
                    break
            if offers is not None:
                break
        if offers is None:
            raise RuntimeError(f'SMSG_LIST_INVENTORY (0x19F) not received from mount vendor {vendor_entry}')

        offer = next((r for r in offers if int(r['item']) == entry), None)
        if offer is None:
            raise RuntimeError(f'mount item {entry} not sold by vendor {vendor_entry}')
        price = int(offer['price'])
        before_money = read_coinage(safe(backend, char_guid), char_guid)
        if before_money is None or before_money - price < int(reserve_copper):
            raise RuntimeError(
                f'insufficient copper for mount item {entry}: have={before_money}, price={price}, reserve={reserve_copper}'
            )

        buy_base = int(getattr(backend, 'cursor', 0) or 0)
        buy_reply = backend.rpc('bridge.buy_item', {
            'vendorGuid': vguid,
            'item': entry,
            'vendorSlot': int(offer['slot']),
            'count': 1,
        })
        if isinstance(buy_reply, dict) and 'error' in buy_reply:
            raise RuntimeError(f'buy_item rejected for mount {entry}: {buy_reply}')

        buy_deadline = clock_fn() + float(timeout)
        pkt_ok = False
        while clock_fn() < buy_deadline:
            sleep_fn(0.15)
            st = safe(backend, char_guid)
            for ev in st.get('event_log') or ():
                if int(ev.get('sequence') or 0) <= buy_base:
                    continue
                op = ev.get('opcode')
                if op in (0x1A5, 0x112):
                    raise RuntimeError(f'mount buy failed by server packet opcode={op:#x}')
                if op == 0x1A4 and ev.get('payload_base64'):
                    raw = base64.b64decode(ev['payload_base64'])
                    if len(raw) == 20:
                        vg_u64, vs, _, cnt = struct.unpack('<QIiI', raw)
                        if str(vg_u64) == vguid and vs == int(offer['slot']) and cnt == 1:
                            pkt_ok = True
            carried = _find_carried_entry(st, char_guid, entry)
            after_money = read_coinage(st, char_guid)
            if carried is not None and (pkt_ok or (after_money is not None and after_money == before_money - price)):
                purchase_rec = {
                    'vendor_entry': int(vendor_entry),
                    'vendor_guid': vguid,
                    'vendor_slot': int(offer['slot']),
                    'price_copper': price,
                    'money_before': before_money,
                    'money_after': after_money,
                    'buy_packet_ack': pkt_ok,
                    'item_guid': carried['item_guid'],
                }
                break
        if carried is None:
            raise RuntimeError(f'mount item {entry} purchase unconfirmed in bags (no retry)')
        if save_fn is not None:
            save_fn()

    # Now learn the carried mount item via CMSG_USE_ITEM (bridge.use_food, spell 55884)
    use_reply = backend.rpc('bridge.use_food', {
        'bag': carried['bag'],
        'slot': carried['slot'],
        'castCount': 1,
        'entry': entry,
        'itemGuid': carried['item_guid'],
    })
    if isinstance(use_reply, dict) and 'error' in use_reply:
        raise RuntimeError(f'bridge.use_food rejected for mount item {entry}: {use_reply}')

    consumed = False
    spell_learned = False
    learn_deadline = clock_fn() + float(timeout)
    while clock_fn() < learn_deadline:
        sleep_fn(0.25)
        st = safe(backend, char_guid)
        if _find_carried_entry(st, char_guid, entry) is None:
            consumed = True
        if target_spell in extract_known_spells_from_state(st):
            spell_learned = True
        if consumed and spell_learned:
            break

    if not consumed and not spell_learned:
        raise RuntimeError(f'mount item {entry} learn unconfirmed (consumed={consumed}, spell_learned={spell_learned})')
    if save_fn is not None:
        save_fn()
    return {
        'status': 'learned_verified',
        'mount_item': entry,
        'mount_spell': target_spell,
        'purchased': purchase_rec,
        'consumed': consumed,
        'spell_learned': spell_learned,
    }


def collect_safe_mail_at_mailbox(
    backend,
    char_guid,
    mailbox_entry,
    *,
    subject_filters=(),
    allow_all_subjects=False,
    report_money,
    report_items,
    save_fn,
    request_list_fn=request_mail_list,
    take_money_fn=take_mail_money_verified,
    take_item_fn=take_mail_item_verified,
):
    """Collect money & safe non-COD attachments from mailbox using mail_equip_once CLS-04 guards."""
    mb_guid, mails = request_list_fn(backend, char_guid, mailbox_entry)
    safe_mails, skipped = filter_safe_mails(
        mails, subject_filters=subject_filters, allow_all_subjects=allow_all_subjects,
    )
    money_taken = 0
    items_taken = 0
    for m in safe_mails:
        if int(m.get('money') or 0) > 0:
            take_money_fn(backend, char_guid, mb_guid, m, report_money, save_fn)
            money_taken += int(m['money'])
        for att in m.get('items') or ():
            row = dict(att, mail_id=m['mail_id'], subject=m.get('subject', ''))
            take_item_fn(backend, char_guid, mb_guid, row, report_items, save_fn)
            items_taken += 1
    return {
        'status': 'mail_collected',
        'mailbox_entry': int(mailbox_entry),
        'mailbox_guid': mb_guid,
        'total_mails': len(mails),
        'safe_mails': len(safe_mails),
        'skipped_mails': skipped,
        'money_taken_copper': money_taken,
        'items_taken_count': items_taken,
    }


def compute_training_reserve(
    *,
    base_reserve=50,
    will_learn_riding=False,
    riding_spell=APPRENTICE_RIDING_SPELL,
    will_buy_mount=False,
    mount_item=1132,
    known_spells=(),
):
    """Reserve copper during class training so riding & mount purchases never run short."""
    known = {int(s) for s in (known_spells or ())}
    reserve = int(base_reserve)
    if will_learn_riding and int(riding_spell) not in known:
        reserve += RIDING_RESERVE_COPPER.get(int(riding_spell), 40000)
    if will_buy_mount:
        target_spell = MOUNT_ITEM_TO_SPELL.get(int(mount_item))
        if target_spell is not None and target_spell not in known:
            reserve += MOUNT_RESERVE_COPPER.get(int(mount_item), 10000)
    return reserve


def execute_hub_session(
    backend,
    milestones,
    *,
    char_guid,
    bind_innkeeper=False,
    collect_mail=False,
    mailbox_npc='inn_mailbox',
    mail_subject_filters=(),
    allow_all_mail_subjects=False,
    train_warrior=False,
    max_level=20,
    learn_riding=False,
    riding_spell=APPRENTICE_RIDING_SPELL,
    buy_mount=False,
    mount_item=1132,
    reserve_copper=50,
    return_to_inn=False,
    max_start_snap_yd=12.0,
    report=None,
    save_fn=None,
    follow_fn=follow_detour_corridor,
    train_fn=train_all_at_npc,
    bind_fn=bind_hearthstone_at_innkeeper,
    riding_fn=learn_riding_skill_at_trainer,
    mount_fn=buy_and_learn_mount_at_vendor,
    mail_fn=collect_safe_mail_at_mailbox,
):
    """Execute requested town hub stops in optimal route order within one login session."""
    rep = report if report is not None else {
        'legs': [], 'purchases': [], 'mail_money': [], 'mail_items': [],
    }
    rep.setdefault('legs', [])
    rep.setdefault('purchases', [])
    rep.setdefault('mail_money', [])
    rep.setdefault('mail_items', [])

    def _save(*_):
        if save_fn is not None:
            save_fn()

    state = safe(backend, char_guid)
    if (state.get('self') or {}).get('mounted'):
        rep['initial_dismount'] = dismount_if_mounted(backend, reason='town_hub_start')
        state = safe(backend, char_guid)

    cur_pos = (
        getattr(backend, 'submitted_position', None)
        or getattr(backend, 'observed_position', None)
        or ((state.get('self') or {}).get('movement') or {}).get('position_xyzo')
    )
    if not cur_pos:
        raise RuntimeError('current position unknown at town hub start')

    current_anchor, snap_dist = find_nearest_anchor(milestones, cur_pos, max_dist=max_start_snap_yd)
    rep['start_anchor'] = current_anchor
    rep['start_snap_yd'] = snap_dist
    _save()

    npcs = milestones.get('npcs') or {}

    def _goto(npc_key):
        nonlocal current_anchor
        target_anchor = resolve_npc_anchor(milestones, npc_key)
        current_anchor = walk_between_anchors(
            backend, milestones, current_anchor, target_anchor,
            report_legs=rep['legs'], save_fn=_save, follow_fn=follow_fn,
        )

    # 1. Bind Hearthstone at Innkeeper first (if near Inn / Drag, saves backtracking)
    if bind_innkeeper:
        if 'innkeeper' not in npcs:
            raise RuntimeError('milestones JSON missing npcs.innkeeper')
        _goto('innkeeper')
        rep['bind_innkeeper'] = bind_fn(
            backend, char_guid, int(npcs['innkeeper']['entry']), save_fn=_save,
        )

    # 2. Collect mail before spending gold (gets mailed gold/bags early!)
    if collect_mail:
        mb_key = mailbox_npc if mailbox_npc in npcs else 'mailbox'
        if mb_key not in npcs:
            raise RuntimeError(f'milestones JSON missing mailbox key {mb_key!r}')
        _goto(mb_key)
        rep['mail'] = mail_fn(
            backend, char_guid, int(npcs[mb_key]['entry']),
            subject_filters=mail_subject_filters,
            allow_all_subjects=allow_all_mail_subjects,
            report_money=rep['mail_money'],
            report_items=rep['mail_items'],
            save_fn=_save,
        )

    # 3. Warrior class trainer (preserving copper for riding + mount!)
    if train_warrior:
        if 'warrior_trainer' not in npcs:
            raise RuntimeError('milestones JSON missing npcs.warrior_trainer')
        _goto('warrior_trainer')
        known_now = extract_known_spells_from_state(safe(backend, char_guid))
        train_reserve = compute_training_reserve(
            base_reserve=reserve_copper,
            will_learn_riding=learn_riding,
            riding_spell=riding_spell,
            will_buy_mount=buy_mount,
            mount_item=mount_item,
            known_spells=known_now,
        )
        rep['warrior_training_reserve_copper'] = train_reserve
        rep['warrior_training'] = train_fn(
            backend, char_guid, int(npcs['warrior_trainer']['entry']),
            max_level=max_level, reserve=train_reserve, report=rep, save=_save,
        )

    # 4. Riding trainer (4752 Kildar -> 33388 Apprentice Riding)
    if learn_riding:
        if 'riding_trainer' not in npcs:
            raise RuntimeError('milestones JSON missing npcs.riding_trainer')
        _goto('riding_trainer')
        known_now = extract_known_spells_from_state(safe(backend, char_guid))
        riding_reserve = compute_training_reserve(
            base_reserve=reserve_copper,
            will_learn_riding=False,
            will_buy_mount=buy_mount,
            mount_item=mount_item,
            known_spells=known_now,
        )
        rep['riding'] = riding_fn(
            backend, char_guid, int(npcs['riding_trainer']['entry']),
            riding_spell=riding_spell,
            reserve_copper=riding_reserve,
            report=rep,
            save_fn=_save,
        )

    # 5. Mount vendor (3362 Ogunaro Wolfrunner, 8.4yd east of Kildar -> buy & learn 60% Orc wolf)
    if buy_mount:
        if 'mount_vendor' not in npcs:
            raise RuntimeError('milestones JSON missing npcs.mount_vendor')
        _goto('mount_vendor')
        rep['mount'] = mount_fn(
            backend, char_guid, int(npcs['mount_vendor']['entry']),
            mount_item_entry=mount_item,
            reserve_copper=reserve_copper,
            save_fn=_save,
        )

    # 6. Optional return to Innkeeper for rested logout
    if return_to_inn and 'innkeeper' in npcs:
        _goto('innkeeper')

    rep['end_anchor'] = current_anchor
    rep['status'] = 'hub_milestone_verified'
    _save()
    return rep


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run-id', required=True)
    ap.add_argument('--char-guid', default='14')
    ap.add_argument('--milestones', type=Path, default=ROOT / 'data/towns/orgrimmar_milestones.json')
    ap.add_argument('--all-lv20', action='store_true',
                    help='One-shot lv20 Orgrimmar hub: bind Hearthstone + collect mail + train warrior <=20 + learn 33388 riding + buy & learn 60%% wolf')
    ap.add_argument('--bind-innkeeper', action='store_true')
    ap.add_argument('--collect-mail', action='store_true')
    ap.add_argument('--mailbox-npc', default='inn_mailbox', choices=('inn_mailbox', 'mailbox'))
    ap.add_argument('--mail-subject', action='append', default=[])
    ap.add_argument('--allow-all-mail-subjects', action='store_true')
    ap.add_argument('--train-warrior', action='store_true')
    ap.add_argument('--max-level', type=int, default=20)
    ap.add_argument('--learn-riding', action='store_true')
    ap.add_argument('--riding-spell', type=int, default=APPRENTICE_RIDING_SPELL)
    ap.add_argument('--buy-mount', action='store_true')
    ap.add_argument('--mount-item', type=int, default=1132,
                    help='Orc wolf mount item entry (lv20 60%%: 1132/5665/5668/46099; lv40 100%%: 18796/18797/18798)')
    ap.add_argument('--reserve-copper', type=int, default=50)
    ap.add_argument('--return-to-inn', action='store_true')
    ap.add_argument('--max-start-snap-yd', type=float, default=12.0)
    args = ap.parse_args()

    if args.all_lv20:
        args.bind_innkeeper = True
        args.collect_mail = True
        args.allow_all_mail_subjects = True
        args.train_warrior = True
        args.learn_riding = True
        args.buy_mount = True
        args.return_to_inn = True

    if not any((args.bind_innkeeper, args.collect_mail, args.train_warrior, args.learn_riding, args.buy_mount)):
        ap.error('select at least one action (--all-lv20 or --bind-innkeeper/--collect-mail/--train-warrior/--learn-riding/--buy-mount)')

    ms_path = args.milestones if args.milestones.is_file() else (ROOT / args.milestones)
    milestones = json.loads(ms_path.read_text(encoding='utf-8'))

    report_path = ROOT / f'results/pure_network/riding_mount_{args.run_id}.json'
    if report_path.exists():
        raise SystemExit(f'report already exists: {report_path}')

    db_before = _preflight_db_and_ps(args.char_guid)

    lock_file = None
    if fcntl is not None:
        lock_path = ROOT / '.cache/level15_chain.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open('a+')
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    os.environ.setdefault('AGENT_WOW_CLI', '/home/wowlab/wow-research/agent-wow-cli-local18')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ID', '1')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ADDRESS', '127.0.0.1:8085')
    os.environ.setdefault('AGENT_WOW_MMAPS', '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')
    default_bridge = Path('/home/wowlab/wow-research/spellcapture18-session2')
    if 'AGENT_WOW_BRIDGE_DIR' not in os.environ and (default_bridge / 'config.yaml').is_file():
        os.environ['AGENT_WOW_BRIDGE_DIR'] = str(default_bridge)
    configure_session_env()

    char_guid = str(args.char_guid)
    backend = PureNetworkBackend(args.run_id, self_guid=char_guid)
    report = {
        'run_id': args.run_id,
        'char_guid': char_guid,
        'milestones_file': str(ms_path),
        'status': 'started',
        'started_at': time.time(),
        'db_before': db_before,
        'legs': [],
        'purchases': [],
        'mail_money': [],
        'mail_items': [],
    }

    def save(*_):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = report_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(report_path)

    try:
        backend.open()
        report['before'] = snapshot(safe(backend, char_guid), self_guid=char_guid)
        save()
        execute_hub_session(
            backend,
            milestones,
            char_guid=char_guid,
            bind_innkeeper=args.bind_innkeeper,
            collect_mail=args.collect_mail,
            mailbox_npc=args.mailbox_npc,
            mail_subject_filters=tuple(args.mail_subject),
            allow_all_mail_subjects=args.allow_all_mail_subjects,
            train_warrior=args.train_warrior,
            max_level=args.max_level,
            learn_riding=args.learn_riding,
            riding_spell=args.riding_spell,
            buy_mount=args.buy_mount,
            mount_item=args.mount_item,
            reserve_copper=args.reserve_copper,
            return_to_inn=args.return_to_inn,
            max_start_snap_yd=args.max_start_snap_yd,
            report=report,
            save_fn=save,
        )
        # Brief resting-zone settle before clean logout
        for _ in range(2):
            safe(backend, char_guid)
            time.sleep(0.5)
        report['after'] = snapshot(safe(backend, char_guid), self_guid=char_guid)
    except Exception as exc:
        report['status'] = 'failed'
        report['error'] = f'{type(exc).__name__}: {exc}'
        save()
    finally:
        try:
            finish_session(
                backend,
                report=report,
                hold_ownership=True,
                finish_budget_seconds=20.0,
                checkpoint=save,
            )
        except Exception as exc:
            report['exit_error'] = str(exc)
        try:
            backend.close()
        except Exception:
            pass
        report['finished_at'] = time.time()
        save()
        if lock_file is not None:
            lock_file.close()

    print(json.dumps({
        'run_id': report['run_id'],
        'char_guid': report['char_guid'],
        'status': report['status'],
        'start_anchor': report.get('start_anchor'),
        'end_anchor': report.get('end_anchor'),
        'bind_innkeeper': report.get('bind_innkeeper'),
        'riding': report.get('riding'),
        'mount': report.get('mount'),
        'warrior_training': report.get('warrior_training'),
        'mail': report.get('mail'),
        'error': report.get('error'),
    }, indent=2))
    if report['status'] != 'hub_milestone_verified':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
