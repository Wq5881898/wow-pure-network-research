"""Safe mail pickup (CLS-04 cod==0), bags-first 19..22 equip, full 0..18 gear equip, and optional Razor Hill prep.

Strictly aligned with local AzerothCore 3.3.5a MailHandler.cpp (SMSG_MAIL_LIST_RESULT 0x23B)
and Player.cpp (SMSG_SEND_MAIL_RESULT 0x239). Honors exclusive owner lock, independent DB + ps
preflight (allowing resting bit 0x20), prebuilt AGENT_WOW_BRIDGE_DIR, and clean finish_session.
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

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows unit test import
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_class_safety import check_mail_attachment_safety
from agent_wow_consumables import load_consumables_catalog
from agent_wow_exit_recovery import finish_session
from agent_wow_session import PureNetworkBackend
from agent_wow_town_service import (
    _buy_consumables_from_vendor,
    carried_item_slots,
    parse_vendor_inventory,
    read_coinage,
)
from city_milestone_runner import train_all_at_npc
from corpse_recovery_run import configure_session_env, follow_detour_corridor
from train_warrior_once import safe


MAX_INSPECTED_ENCHANTMENT_SLOT = 7  # AzerothCore Item.h

# AzerothCore ItemTemplate.h InventoryType -> WoW 3.3.5a 0-based equipment/bag slots (0..22).
INVTYPE_TO_SLOTS = {
    1: (0,),          # INVTYPE_HEAD -> HEAD (slot 1 in 1-based UI)
    2: (1,),          # INVTYPE_NECK -> NECK
    3: (2,),          # INVTYPE_SHOULDERS -> SHOULDERS
    4: (3,),          # INVTYPE_BODY -> SHIRT
    5: (4,),          # INVTYPE_CHEST -> CHEST
    20: (4,),         # INVTYPE_ROBE -> CHEST
    6: (5,),          # INVTYPE_WAIST -> WAIST
    7: (6,),          # INVTYPE_LEGS -> LEGS
    8: (7,),          # INVTYPE_FEET -> FEET
    9: (8,),          # INVTYPE_WRISTS -> WRISTS
    10: (9,),         # INVTYPE_HANDS -> HANDS
    11: (10, 11),     # INVTYPE_FINGER -> FINGER1, FINGER2
    12: (12, 13),     # INVTYPE_TRINKET -> TRINKET1, TRINKET2
    16: (14,),        # INVTYPE_CLOAK -> BACK
    17: (15,),        # INVTYPE_2HWEAPON -> MAINHAND
    21: (15,),        # INVTYPE_WEAPONMAINHAND -> MAINHAND
    13: (15, 16),     # INVTYPE_WEAPON -> MAINHAND (or OFFHAND)
    14: (16,),        # INVTYPE_SHIELD -> OFFHAND
    22: (16,),        # INVTYPE_WEAPONOFFHAND -> OFFHAND
    23: (16,),        # INVTYPE_HOLDABLE -> OFFHAND
    15: (17,),        # INVTYPE_RANGED -> RANGED
    25: (17,),        # INVTYPE_THROWN -> RANGED
    26: (17,),        # INVTYPE_RANGEDRIGHT -> RANGED
    28: (17,),        # INVTYPE_RELIC -> RANGED
    19: (18,),        # INVTYPE_TABARD -> TABARD (slot 19 in 1-based UI)
    18: (19, 20, 21, 22),  # INVTYPE_BAG -> BAG1..BAG4
}


def decode_mail_list_result(raw):
    """Decode SMSG_MAIL_LIST_RESULT (0x23B) per AzerothCore MailHandler.cpp::HandleGetMailList."""
    if len(raw) < 5:
        raise ValueError(f'truncated SMSG_MAIL_LIST_RESULT header: len={len(raw)}')
    pos = 0
    real_count, mail_count = struct.unpack_from('<IB', raw, pos)
    pos += 5
    mails = []
    for _ in range(mail_count):
        msg_start = pos
        if pos + 7 > len(raw):
            raise ValueError('truncated mail entry header')
        msg_size, mail_id, msg_type = struct.unpack_from('<HIB', raw, pos)
        pos += 7
        if msg_type == 0:  # MAIL_NORMAL -> uint64 player guid
            sender = str(struct.unpack_from('<Q', raw, pos)[0])
            pos += 8
        else:  # MAIL_CREATURE / GAMEOBJECT / AUCTION / CALENDAR -> uint32
            sender = str(struct.unpack_from('<I', raw, pos)[0])
            pos += 4
        cod, _unk, stationery, money, checked, days_left, template_id = struct.unpack_from(
            '<IIIIIfI', raw, pos
        )
        pos += 28
        end_subj = raw.index(b'\x00', pos)
        subject = raw[pos:end_subj].decode('utf-8', 'replace')
        pos = end_subj + 1
        end_body = raw.index(b'\x00', pos)
        body = raw[pos:end_body].decode('utf-8', 'replace')
        pos = end_body + 1
        item_count = raw[pos]
        pos += 1
        items = []
        for _idx in range(item_count):
            item_index, item_low_guid, entry = struct.unpack_from('<BII', raw, pos)
            pos += 9
            pos += MAX_INSPECTED_ENCHANTMENT_SLOT * 3 * 4
            rand_prop, suffix, stack, charges, max_dur, dur, _unk_b = struct.unpack_from(
                '<iIIIIIB', raw, pos
            )
            pos += 25
            items.append({
                'index': int(item_index),
                'item_low_guid': int(item_low_guid),
                'entry': int(entry),
                'stack': int(stack),
                'durability': int(dur),
                'max_durability': int(max_dur),
            })
        parsed_len = pos - msg_start
        # AzerothCore MailHandler.cpp computes next_mail_size with `4 * 8` instead of `4 * 7` (+4 bytes).
        if msg_size not in (parsed_len, parsed_len + 4):
            raise ValueError(
                f'mail_id={mail_id} size mismatch: parsed {parsed_len} != header {msg_size}'
            )
        mails.append({
            'mail_id': int(mail_id),
            'msg_type': int(msg_type),
            'sender': sender,
            'cod': int(cod),
            'stationery': int(stationery),
            'money': int(money),
            'checked': int(checked),
            'days_left': round(float(days_left), 4),
            'template_id': int(template_id),
            'subject': subject,
            'body': body,
            'item_count': int(item_count),
            'has_item': bool(items),
            'attachments': items,
        })
    if pos != len(raw):
        raise ValueError(f'SMSG_MAIL_LIST_RESULT trailing bytes: parsed {pos} != len {len(raw)}')
    return {'real_count': int(real_count), 'mail_count': int(mail_count), 'mails': mails}


def decode_send_mail_result(raw):
    """Decode SMSG_SEND_MAIL_RESULT (0x239) per AzerothCore Player.cpp::SendMailResult."""
    if len(raw) < 12:
        raise ValueError(f'truncated SMSG_SEND_MAIL_RESULT: len={len(raw)}')
    mail_id, action, error = struct.unpack_from('<III', raw, 0)
    out = {'mail_id': int(mail_id), 'action': int(action), 'error': int(error)}
    if error == 1 and len(raw) >= 16:  # MAIL_ERR_EQUIP_ERROR
        out['equip_error'] = int(struct.unpack_from('<I', raw, 12)[0])
    elif action == 2 and len(raw) >= 20:  # MAIL_ITEM_TAKEN
        low_guid, count = struct.unpack_from('<II', raw, 12)
        out['item_low_guid'] = int(low_guid)
        out['item_count'] = int(count)
    return out


def validate_mail_pickup_args(*, skip_mail=False, subject_filters=(), allow_all_subjects=False):
    """Enforce explicit --subject-filter unless --allow-all-subjects or --skip-mail is set."""
    if skip_mail:
        return
    needles = [str(s).strip() for s in (subject_filters or ()) if str(s).strip()]
    if not needles and not allow_all_subjects:
        raise ValueError(
            'Refusing to pick up all mails without --subject-filter; pass --subject-filter <substr> '
            'or explicitly pass --allow-all-subjects.'
        )


def filter_safe_mails(mails, *, subject_filters=(), allow_all_subjects=False):
    """Filter mails via CLS-04 check_mail_attachment_safety (cod == 0) and required subject substrings."""
    needles = [str(s).strip().lower() for s in (subject_filters or ()) if str(s).strip()]
    if not needles and not allow_all_subjects:
        raise ValueError(
            'filter_safe_mails requires explicit subject_filters unless allow_all_subjects=True'
        )
    safe_mails = []
    skipped = []
    for m in mails:
        ok, reason = check_mail_attachment_safety(m)
        if not ok:
            skipped.append({'mail_id': m.get('mail_id'), 'subject': m.get('subject'), 'cod': m.get('cod'), 'reason': reason})
            continue
        if needles:
            subj = (m.get('subject') or '').lower()
            if not any(n in subj for n in needles):
                skipped.append({'mail_id': m.get('mail_id'), 'subject': m.get('subject'), 'cod': m.get('cod'), 'reason': 'subject_filtered'})
                continue
        safe_mails.append(m)
    return safe_mails, skipped


def query_item_templates(entries):
    """Read-only lookup of item_template metadata from local acore_world."""
    uniq = sorted({int(e) for e in entries if int(e) > 0})
    if not uniq:
        return {}
    if os.name != 'nt':
        win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
        code = (
            'import json,sys;sys.path.insert(0,"scripts");'
            'from mail_equip_once import query_item_templates;'
            f'print(json.dumps(query_item_templates({uniq!r})))'
        )
        out = subprocess.check_output([win_py, '-B', '-c', code], cwd=str(ROOT), text=True, timeout=20)
        return {int(k): v for k, v in json.loads(out).items()}
    from leveling_run import MYSQL, database_settings

    host, port, user, password, _ = database_settings()
    wanted = ','.join(map(str, uniq))
    sql = (
        'SELECT entry, name, class, subclass, InventoryType, ContainerSlots, '
        'RequiredLevel, Quality, ItemLevel, SellPrice '
        f'FROM item_template WHERE entry IN ({wanted});'
    )
    res = subprocess.run(
        [MYSQL, '-h', host, '-P', port, '-u', user, '-N', '-B', 'acore_world', '-e', sql],
        env={**os.environ, 'MYSQL_PWD': password},
        capture_output=True, text=True, timeout=20,
    )
    if res.returncode != 0:
        raise RuntimeError(f'item_template query failed: {res.stderr.strip()}')
    meta = {}
    for line in res.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) < 10:
            continue
        entry = int(parts[0])
        meta[entry] = {
            'entry': entry,
            'name': parts[1],
            'class': int(parts[2]),
            'subclass': int(parts[3]),
            'inventory_type': int(parts[4]),
            'container_slots': int(parts[5]),
            'required_level': int(parts[6]),
            'quality': int(parts[7]),
            'item_level': int(parts[8]),
            'sell_price': int(parts[9]),
        }
    return meta


def split_bag_and_gear_attachments(safe_mails, item_meta):
    """Order attachments: Phase 1 bags (largest ContainerSlots first), Phase 2 non-bag items."""
    bags = []
    others = []
    for m in safe_mails:
        mid = int(m['mail_id'])
        subj = m.get('subject') or ''
        for att in m.get('attachments') or ():
            entry = int(att['entry'])
            info = item_meta.get(entry) or {}
            row = {
                'mail_id': mid,
                'subject': subj,
                'item_low_guid': int(att['item_low_guid']),
                'entry': entry,
                'stack': int(att.get('stack') or 1),
                'name': info.get('name', str(entry)),
                'inventory_type': int(info.get('inventory_type') or 0),
                'container_slots': int(info.get('container_slots') or 0),
                'required_level': int(info.get('required_level') or 0),
                'quality': int(info.get('quality') or 0),
                'item_level': int(info.get('item_level') or 0),
            }
            if row['inventory_type'] == 18 or info.get('class') == 1:
                bags.append(row)
            else:
                others.append(row)
    bags.sort(key=lambda r: (-r['container_slots'], -r['item_level'], r['mail_id'], r['item_low_guid']))
    return bags, others


def plan_equipment_slots(
    taken_items,
    item_meta,
    *,
    player_level,
    prefer_2h=True,
    max_zero_req_ilvl_delta=10,
):
    """Build ordered [(slot, item_record), ...] for equipment slots 0..18 (WoW UI 1..19).

    Defers items whose RequiredLevel > player_level, and also defers high-level quest gear
    with RequiredLevel == 0 when ItemLevel > player_level + max_zero_req_ilvl_delta (e.g.
    Whirlwind Axe 6975 ilvl 40 or Brutal armor 7130/7132/7133 ilvl 29-31 at Lv 10).
    Handles dual rings (10,11), dual trinkets (12,13), and 2H vs 1H+shield conflicts cleanly.
    """
    eligible = []
    deferred = []
    for row in taken_items:
        entry = int(row['entry'])
        info = item_meta.get(entry) or {}
        inv = int(info.get('inventory_type') or row.get('inventory_type') or 0)
        if inv not in INVTYPE_TO_SLOTS or inv == 18:
            continue
        req_lv = int(info.get('required_level') or row.get('required_level') or 0)
        ilvl = int(info.get('item_level') or row.get('item_level') or 0)
        if req_lv > int(player_level):
            deferred.append({
                'entry': entry,
                'name': info.get('name', str(entry)),
                'required_level': req_lv,
                'item_level': ilvl,
                'reason': 'level_too_low',
            })
            continue
        if req_lv == 0 and ilvl > int(player_level) + int(max_zero_req_ilvl_delta):
            deferred.append({
                'entry': entry,
                'name': info.get('name', str(entry)),
                'required_level': req_lv,
                'item_level': ilvl,
                'reason': 'zero_req_level_ilvl_too_high',
            })
            continue
        score = (ilvl, int(info.get('quality') or 0), -int(row.get('item_low_guid') or 0))
        eligible.append((score, inv, row))

    # Sort best item_level/quality first.
    eligible.sort(key=lambda x: x[0], reverse=True)
    has_2h = any(inv == 17 for _, inv, _ in eligible)
    chosen = {}  # slot -> (inv, row)

    for _score, inv, row in eligible:
        if inv == 17 and not prefer_2h and 15 in chosen:
            continue
        if inv in (14, 22, 23) and prefer_2h and has_2h:
            continue  # Do not overwrite 2H main-hand with shield/off-hand.
        slots = INVTYPE_TO_SLOTS[inv]
        if inv == 13 and prefer_2h and has_2h:
            continue  # 1H weapon skipped when equipping a 2H weapon.
        for slot in slots:
            if slot not in chosen:
                chosen[slot] = (inv, row)
                break

    ordered = [(slot, chosen[slot][1]) for slot in sorted(chosen.keys())]
    return ordered, deferred


def all_equipped_slots(state, char_guid):
    """Read equipped GUIDs for slots 0..22 (0..18 gear + 19..22 bags) via update fields 324+2*slot."""
    fields = {}
    for ev in (state or {}).get('event_log') or ():
        if str(ev.get('guid')) == str(char_guid):
            fields.update(ev.get('fields') or {})
    out = {}
    for slot in range(23):
        lo = int(fields.get(str(324 + slot * 2), 0) or 0)
        hi = int(fields.get(str(325 + slot * 2), 0) or 0)
        out[slot] = str(lo | (hi << 32))
    return out


def _events(backend, opcode, baseline):
    return [
        e for e in backend.drain()['event_log']
        if e.get('opcode') == opcode and e['sequence'] > baseline
    ]


def request_mail_list(backend, char_guid, mailbox_entry):
    state = safe(backend, char_guid)
    matches = [o for o in state.get('visible_objects', []) if o.get('entry') == mailbox_entry]
    if not matches:
        raise RuntimeError(f'mailbox entry={mailbox_entry} not visible')
    here = list((backend.submitted_position or backend.observed_position)[:3])
    matches.sort(key=lambda o: math.dist(here, ((o.get('movement') or {}).get('position_xyzo') or here)[:3]))
    mb_guid = str(matches[0]['guid'])
    baseline = backend.cursor
    reply = backend.rpc('bridge.mail_list', {'guid': mb_guid})
    if isinstance(reply, dict) and 'error' in reply:
        raise RuntimeError(f'mail_list RPC rejected: {reply}')
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        for ev in _events(backend, 0x23b, baseline):
            return mb_guid, decode_mail_list_result(base64.b64decode(ev['payload_base64']))
        time.sleep(0.2)
    raise RuntimeError(f'SMSG_MAIL_LIST_RESULT (0x23B) timeout for mailbox={mb_guid}')


def take_mail_money_verified(backend, char_guid, mb_guid, mail_row, report_list, save):
    mail_id = int(mail_row['mail_id'])
    expected = int(mail_row['money'])
    if expected <= 0:
        return
    before = read_coinage(safe(backend, char_guid), char_guid)
    row = {'mail_id': mail_id, 'expected_copper': expected, 'money_before': before, 'dispatched': True}
    report_list.append(row)
    baseline = backend.cursor
    save()
    reply = backend.rpc('bridge.mail_take_money', {'mailboxGuid': mb_guid, 'mailId': mail_id})
    row['reply'] = reply
    if isinstance(reply, dict) and 'error' in reply:
        raise RuntimeError(f'mail_take_money rejected for mail={mail_id}: {reply}')
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        for ev in _events(backend, 0x239, baseline):
            dec = decode_send_mail_result(base64.b64decode(ev['payload_base64']))
            if dec['mail_id'] == mail_id:
                row['mail_result'] = dec
                if dec['error'] != 0:
                    raise RuntimeError(f'mail_take_money server error: {dec}')
        after = read_coinage(safe(backend, char_guid), char_guid)
        if before is not None and after is not None and (after - before) == expected:
            row['money_after'] = after
            row['confirmed'] = True
            save()
            return
        time.sleep(0.15)
    raise RuntimeError(f'mail_take_money unconfirmed for mail={mail_id}')


def take_mail_item_verified(backend, char_guid, mb_guid, att, report_list, save):
    mail_id = int(att['mail_id'])
    low_guid = int(att['item_low_guid'])
    row = {
        'mail_id': mail_id,
        'item_low_guid': low_guid,
        'entry': int(att['entry']),
        'name': att.get('name'),
        'dispatched': True,
    }
    report_list.append(row)
    baseline = backend.cursor
    save()
    reply = backend.rpc('bridge.mail_take_item', {
        'mailboxGuid': mb_guid,
        'mailId': mail_id,
        'itemLowGuid': low_guid,
    })
    row['reply'] = reply
    if isinstance(reply, dict) and 'error' in reply:
        raise RuntimeError(f'mail_take_item rejected: {reply}')
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        for ev in _events(backend, 0x239, baseline):
            dec = decode_send_mail_result(base64.b64decode(ev['payload_base64']))
            if dec['mail_id'] == mail_id and dec.get('item_low_guid', low_guid) == low_guid:
                row['mail_result'] = dec
                if dec['error'] != 0:
                    raise RuntimeError(f'mail_take_item server error: {dec}')
        st = safe(backend, char_guid)
        found = [
            o for o in st.get('visible_objects', [])
            if str(o.get('owner_guid')) == str(char_guid) and (int(o['guid']) & 0xFFFFFFFF) == low_guid
        ]
        if found:
            row['confirmed'] = True
            row['full_guid'] = str(found[0]['guid'])
            save()
            return row
        time.sleep(0.15)
    raise RuntimeError(f'mail_take_item unconfirmed: mail={mail_id} low_guid={low_guid}')


def equip_guid_to_slot(backend, char_guid, item_guid, entry, slot, report_list, save):
    row = {'entry': int(entry), 'slot': int(slot), 'guid': str(item_guid), 'dispatched': True}
    report_list.append(row)
    save()
    reply = backend.rpc('bridge.equip_item', {'itemGuid': str(item_guid), 'slot': int(slot)})
    row['reply'] = reply
    if isinstance(reply, dict) and 'error' in reply:
        raise RuntimeError(f'equip_item rejected for {entry}:{slot}: {reply}')
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        st = safe(backend, char_guid)
        if all_equipped_slots(st, char_guid).get(int(slot)) == str(item_guid):
            row['confirmed'] = True
            save()
            return
        time.sleep(0.15)
    raise RuntimeError(f'equip_item unconfirmed for entry={entry} slot={slot} guid={item_guid}')


def buy_food_at_vendor(backend, char_guid, vendor_entry, *, food_target_count, preferred_food_id, extra_purchases, report, save):
    state = safe(backend, char_guid)
    matches = [
        o for o in state.get('visible_objects', [])
        if o.get('entry') == vendor_entry and o.get('type_id', 3) == 3
    ]
    if not matches:
        raise RuntimeError(f'food vendor entry={vendor_entry} not visible')
    here = list((backend.submitted_position or backend.observed_position)[:3])
    matches.sort(key=lambda o: math.dist(here, ((o.get('movement') or {}).get('position_xyzo') or here)[:3]))
    vguid = str(matches[0]['guid'])
    baseline = backend.cursor
    reply = backend.rpc('bridge.vendor_inventory', {'guid': vguid})
    if isinstance(reply, dict) and 'error' in reply:
        raise RuntimeError(f'vendor_inventory rejected: {reply}')
    offers = None
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        for ev in _events(backend, 0x19f, baseline):
            vg, rows = parse_vendor_inventory(base64.b64decode(ev['payload_base64']))
            if vg == vguid:
                offers = rows
                break
        if offers is not None:
            break
        time.sleep(0.15)
    if offers is None:
        raise RuntimeError(f'SMSG_LIST_INVENTORY timeout for vendor={vendor_entry}')
    catalog = load_consumables_catalog()
    if int(food_target_count) > 0:
        cfg = {
            'enabled': True,
            'resupply': {
                'enabled': True,
                'food_target_count': int(food_target_count),
                'food_min_trigger_count': int(food_target_count),
                'reserve_bag_slots': 4,
                'min_copper_reserve': 5000,
                'emergency_food_count': 20,
            },
        }
        _buy_consumables_from_vendor(
            backend, vguid, offers,
            self_guid=char_guid,
            consumables_cfg=cfg,
            catalog=catalog,
            report=report,
            save_fn=save,
            preferred_food_item_id=preferred_food_id,
        )
    # Optional explicit extra food pre-buy (e.g. Lv15 Mutton Chop 3770:100 while still Lv10).
    for item_entry, target_qty in (extra_purchases or ()):
        offer = next((o for o in offers if int(o['item']) == int(item_entry) and o.get('extended', 0) == 0), None)
        if not offer:
            raise RuntimeError(f'extra food entry={item_entry} not offered by vendor={vendor_entry}')
        buy_count = max(1, int(offer.get('buy_count') or 1))
        while True:
            st = safe(backend, char_guid)
            slots, total_slots = carried_item_slots(st, char_guid)
            by_guid = {str(o.get('guid')): o for o in st.get('visible_objects', [])}
            cur_qty = sum(
                int((by_guid.get(ig) or {}).get('stack_count') or 0)
                for _, _, ig in slots if (by_guid.get(ig) or {}).get('entry') == int(item_entry)
            )
            if cur_qty >= int(target_qty):
                break
            if len(slots) >= max(1, total_slots - 4):
                break
            before_money = read_coinage(st, char_guid)
            row = {'kind': 'extra_food', 'item': int(item_entry), 'count_before': cur_qty, 'money_before': before_money, 'dispatched': True}
            report.setdefault('purchases', []).append(row)
            save()
            rep = backend.rpc('bridge.buy_item', {
                'vendorGuid': vguid, 'item': int(item_entry), 'vendorSlot': int(offer['slot']), 'count': 1,
            })
            row['reply'] = rep
            if isinstance(rep, dict) and 'error' in rep:
                raise RuntimeError(f'extra buy_item rejected: {rep}')
            dl = time.monotonic() + 5.0
            while time.monotonic() < dl:
                st2 = safe(backend, char_guid)
                slots2, _ = carried_item_slots(st2, char_guid)
                by_g2 = {str(o.get('guid')): o for o in st2.get('visible_objects', [])}
                now_qty = sum(
                    int((by_g2.get(ig) or {}).get('stack_count') or 0)
                    for _, _, ig in slots2 if (by_g2.get(ig) or {}).get('entry') == int(item_entry)
                )
                if now_qty >= cur_qty + buy_count:
                    row['count_after'] = now_qty
                    row['money_after'] = read_coinage(st2, char_guid)
                    row['confirmed'] = True
                    save()
                    break
                time.sleep(0.15)
            else:
                raise RuntimeError(f'extra buy_item unconfirmed for entry={item_entry}')


def sell_gray_at_vendor(backend, char_guid, vendor_entry, report_list, save):
    """Sell carried gray (Quality==0, SellPrice>0) items at an in-range vendor."""
    state = safe(backend, char_guid)
    matches = [o for o in state.get('visible_objects', []) if o.get('entry') == vendor_entry]
    if len(matches) != 1:
        raise RuntimeError(f'vendor entry={vendor_entry} not unique in view: {len(matches)}')
    vguid = str(matches[0]['guid'])
    backend.rpc('bridge.vendor_inventory', {'guid': vguid})
    time.sleep(0.5)
    state = safe(backend, char_guid)
    slots, _ = carried_item_slots(state, char_guid)
    by_g = {str(o.get('guid')): o for o in state.get('visible_objects', [])}
    carried = []
    for _bag, _slot, iguid in slots:
        obj = by_g.get(str(iguid))
        if obj and int(obj.get('entry') or 0) > 0:
            carried.append((str(iguid), int(obj['entry']), max(1, int(obj.get('stack_count') or 1))))
    meta = query_item_templates([e for _, e, _ in carried]) if carried else {}
    sold = []
    for iguid, entry, count in carried:
        if entry == 6948:
            continue
        info = meta.get(entry) or {}
        if int(info.get('quality', -1)) != 0 or int(info.get('sell_price') or 0) <= 0:
            continue
        before = read_coinage(safe(backend, char_guid), char_guid)
        row = {'entry': entry, 'name': info.get('name', str(entry)), 'guid': iguid, 'count': count, 'money_before': before, 'dispatched': True}
        report_list.append(row)
        save()
        reply = backend.rpc('bridge.sell_item', {'vendorGuid': vguid, 'itemGuid': iguid, 'count': count})
        row['reply'] = reply
        if isinstance(reply, dict) and 'error' in reply:
            raise RuntimeError(f'sell_item rejected for {iguid}: {reply}')
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl:
            st = safe(backend, char_guid)
            carried_guids = {str(r[2]) for r in carried_item_slots(st, char_guid)[0]}
            if iguid not in carried_guids:
                row['money_after'] = read_coinage(st, char_guid)
                row['confirmed'] = True
                sold.append(row)
                save()
                break
            time.sleep(0.15)
        else:
            raise RuntimeError(f'sell_item unconfirmed for {iguid}')
    return sold


def _free_inventory_slots(state, char_guid):
    slots, total_slots = carried_item_slots(state, char_guid)
    return max(0, int(total_slots) - len(slots)), int(total_slots)


def _preflight_db_and_ps(char_guid, expected_start=None, max_dist=0.35, allowed_starts=None):
    win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
    db_gate = r'C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py'
    db = json.loads(subprocess.check_output(
        [win_py, '-B', db_gate, '--char-guid', str(char_guid)], text=True, timeout=15
    ))
    ps = subprocess.check_output(['ps', '-eo', 'args'], text=True)
    if (db['online'] or (int(db.get('flags') or 0) & ~0x20) != 0 or db['health'] <= 0
            or 'agent-wow-cli' in ps or 'netprobe_idle.py _hold' in ps
            or 'leveling_rectangle.py _worker' in ps):
        raise SystemExit(f'unsafe preflight for mail_equip_once: db={db}')
    if allowed_starts:
        if not any(math.dist(db['position'][:3], pt[:3]) <= max_dist for pt in allowed_starts.values()):
            raise SystemExit(f"not at any milestone anchor {list(allowed_starts.keys())}: db_pos={db['position']}")
    elif expected_start is not None and math.dist(db['position'][:3], expected_start[:3]) > max_dist:
        raise SystemExit(f"not at expected start {expected_start[:3]}: db_pos={db['position']}")
    return db


def parse_extra_food_specs(specs):
    out = []
    for raw in (specs or ()):
        parts = str(raw).strip().split(':')
        if len(parts) != 2:
            raise ValueError(f'expected entry:qty, got {raw!r}')
        e, q = int(parts[0]), int(parts[1])
        if e <= 0 or q <= 0:
            raise ValueError(f'invalid extra food spec: {raw!r}')
        out.append((e, q))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run-id', required=True)
    ap.add_argument('--char-guid', required=True)
    ap.add_argument('--mailbox-entry', type=int, default=143981, help='Mailbox gameobject entry (143981=Razor Hill, 143982=Crossroads, 195556=Orgrimmar)')
    ap.add_argument(
        '--subject-filter',
        '--subject-contains',
        dest='subject_filters',
        nargs='*',
        default=[],
        help='Case-insensitive subject substrings required to pick up mail (mandatory unless --allow-all-subjects or --skip-mail)',
    )
    ap.add_argument(
        '--allow-all-subjects',
        action='store_true',
        help='Explicitly opt in to picking up all cod==0 mails without a subject filter',
    )
    ap.add_argument(
        '--max-zero-req-ilvl-delta',
        type=int,
        default=10,
        help='Auto-defer RequiredLevel==0 gear whose ItemLevel > player_level + delta (default: 10)',
    )
    ap.add_argument('--take-money', action='store_true', help='Also take attached money from cod==0 mails')
    ap.add_argument('--no-equip', action='store_true', help='Take mail items without auto-equipping gear (bags 19..22 still equip unless --no-equip-bags)')
    ap.add_argument('--no-equip-bags', action='store_true', help='Do not auto-equip bag items to slots 19..22')
    ap.add_argument('--prefer-shield', action='store_true', help='Prefer 1H+shield over 2H weapon when both are mailed')
    ap.add_argument('--milestones', type=Path, default=None, help='Optional town milestone JSON (e.g. data/towns/razorhill_milestones.json) for single-session walk + train + mail + food + return')
    ap.add_argument('--train-warrior', action='store_true', help='When --milestones is set, visit warrior_trainer first and learn all available spells')
    ap.add_argument('--train-max-level', type=int, default=None)
    ap.add_argument('--buy-food-count', type=int, default=0, help='When --milestones is set, visit food_vendor and top up usable food to this count (e.g. 160)')
    ap.add_argument('--preferred-food-id', type=int, default=None, help='Optional preferred food item entry (e.g. 2287 Haunch of Meat)')
    ap.add_argument('--buy-extra-food', nargs='*', default=[], help='Optional extra entry:qty food pre-buys (e.g. 3770:100 for Lv15 Mutton Chop)')
    ap.add_argument('--skip-mail', action='store_true', help='Skip mailbox step (e.g. buy food & return to anchor)')
    ap.add_argument('--no-return', action='store_true', help='When --milestones is set, stay at last stop instead of returning to rh_anchor')
    args = ap.parse_args()

    try:
        validate_mail_pickup_args(
            skip_mail=args.skip_mail,
            subject_filters=args.subject_filters,
            allow_all_subjects=args.allow_all_subjects,
        )
    except ValueError as exc:
        ap.error(str(exc))

    extra_food = parse_extra_food_specs(args.buy_extra_food)
    milestones = None
    expected_start = None
    allowed_starts = None
    if args.milestones is not None:
        mp = args.milestones if args.milestones.is_file() else (ROOT / args.milestones)
        milestones = json.loads(mp.read_text(encoding='utf-8'))
        anchors = milestones.get('anchors') or {}
        expected_start = anchors.get('rh_anchor')
        allowed_starts = {
            k.replace('_stand', ''): v for k, v in anchors.items()
            if isinstance(v, list) and len(v) >= 3
        }

    report_path = ROOT / f'results/pure_network/mail_equip_{args.run_id}.json'
    if report_path.exists():
        raise SystemExit(f'report exists: {report_path}')

    db_before = _preflight_db_and_ps(
        args.char_guid, expected_start=expected_start, allowed_starts=allowed_starts
    )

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
        'status': 'started',
        'started_at': time.time(),
        'db_before': db_before,
        'legs': [],
        'sales': [],
        'purchases': [],
        'copper_spent': 0,
        'mail_money': [],
        'mail_skipped': [],
        'mail_takes': [],
        'bag_equips': [],
        'gear_equips': [],
        'deferred_equips': [],
    }

    def save(*_):
        tmp = report_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
        tmp.replace(report_path)

    def walk_pts(leg_name, pts):
        moves, landed = follow_detour_corridor(
            backend, pts, phase=f'rh_{leg_name}', require_alive=True, save_fn=save
        )
        report['legs'].append({'name': leg_name, 'chunks': len(moves), 'landed': landed})
        save()

    def walk(leg_name):
        pts = milestones['verified_corridors'][leg_name]
        walk_pts(leg_name, pts)

    try:
        backend.open()
        st = safe(backend, char_guid)
        at_node = None
        if milestones and allowed_starts:
            best_name = min(
                allowed_starts.keys(),
                key=lambda k: math.dist(db_before['position'][:3], allowed_starts[k][:3]),
            )
            at_node = best_name

        # Step A: Optional Warrior Trainer stop (e.g. 3169 Tarshaw Jaggedscar)
        if milestones and args.train_warrior:
            if at_node == 'rh_anchor':
                walk('rh_anchor_to_tarshaw')
                at_node = 'tarshaw'
            elif at_node != 'tarshaw':
                walk(f'{at_node}_to_rh_anchor')
                walk('rh_anchor_to_tarshaw')
                at_node = 'tarshaw'
            t_entry = int(milestones['npcs']['warrior_trainer']['entry'])
            tres = train_all_at_npc(
                backend, char_guid, t_entry,
                max_level=args.train_max_level, reserve=50,
                report=report, save=save,
            )
            report['trained'] = tres
            save()

        # Step B..C2: Mailbox visit (skip if --skip-mail)
        if not args.skip_mail:
            mb_entry = int(milestones['npcs']['mailbox']['entry']) if milestones else int(args.mailbox_entry)
            if milestones and at_node == 'grimtak':
                st = safe(backend, char_guid)
                free_slots, total_slots = _free_inventory_slots(st, char_guid)
                report['free_slots_before_mail'] = {'free': free_slots, 'total': total_slots}
                save()
                fv_entry = int(milestones['npcs']['food_vendor']['entry'])
                sell_gray_at_vendor(backend, char_guid, fv_entry, report['sales'], save)
                walk_pts('grimtak_to_mailbox', list(reversed(milestones['verified_corridors']['mailbox_to_grimtak'])))
                at_node = 'mailbox'
            elif milestones and at_node != 'mailbox':
                if at_node == 'tarshaw':
                    walk('tarshaw_to_mailbox')
                elif at_node == 'rh_anchor':
                    walk('rh_anchor_to_mailbox')
                else:
                    walk(f'{at_node}_to_rh_anchor')
                    walk('rh_anchor_to_mailbox')
                at_node = 'mailbox'

            # Step B2: If backpack is full (< 2 free slots) and we have Grimtak nearby, sell gray junk first!
            st = safe(backend, char_guid)
            free_slots, total_slots = _free_inventory_slots(st, char_guid)
            report['free_slots_before_mail'] = {'free': free_slots, 'total': total_slots}
            save()
            if milestones and free_slots < 2 and 'mailbox_to_grimtak' in (milestones.get('verified_corridors') or {}):
                walk('mailbox_to_grimtak')
                at_node = 'grimtak'
                fv_entry = int(milestones['npcs']['food_vendor']['entry'])
                sell_gray_at_vendor(backend, char_guid, fv_entry, report['sales'], save)
                walk_pts('grimtak_to_mailbox', list(reversed(milestones['verified_corridors']['mailbox_to_grimtak'])))
                at_node = 'mailbox'

            # Step C: Request & parse SMSG_MAIL_LIST_RESULT (0x23B) with strict CLS-04 cod==0 gate
            mb_guid, mail_list = request_mail_list(backend, char_guid, mb_entry)
            report['mailbox_guid'] = mb_guid
            report['mail_count_raw'] = mail_list['mail_count']
            safe_mails, skipped = filter_safe_mails(
                mail_list['mails'],
                subject_filters=args.subject_filters,
                allow_all_subjects=args.allow_all_subjects,
            )
            report['mail_skipped'] = skipped
            save()

            # Step C0: Take mail money first (only cod==0 mails)
            if args.take_money:
                for m in safe_mails:
                    if int(m.get('money') or 0) > 0:
                        take_mail_money_verified(backend, char_guid, mb_guid, m, report['mail_money'], save)

            all_entries = [att['entry'] for m in safe_mails for att in (m.get('attachments') or ())]
            item_meta = query_item_templates(all_entries) if all_entries else {}
            bag_atts, gear_atts = split_bag_and_gear_attachments(safe_mails, item_meta)

            # Step C1: Phase 1 — Take bags ONE BY ONE & immediately equip to slots 19..22 to expand capacity!
            taken_bags = []
            st = safe(backend, char_guid)
            eq_now = all_equipped_slots(st, char_guid)
            empty_bag_slots = [s for s in (19, 20, 21, 22) if eq_now.get(s) in (None, '0')]
            occupied_bag_slots = [s for s in (19, 20, 21, 22) if s not in empty_bag_slots]
            target_bag_slots = empty_bag_slots + occupied_bag_slots
            bag_slot_idx = 0
            for att in bag_atts:
                bag_row = take_mail_item_verified(backend, char_guid, mb_guid, att, report['mail_takes'], save)
                taken_bags.append(bag_row)
                if not args.no_equip_bags and bag_slot_idx < len(target_bag_slots):
                    equip_guid_to_slot(
                        backend, char_guid, bag_row['full_guid'], bag_row['entry'], target_bag_slots[bag_slot_idx],
                        report['bag_equips'], save,
                    )
                    bag_slot_idx += 1

            # Step C2: Phase 2 — Take ALL remaining attachments across all safe mails (>12 items split across 2+ mails)
            taken_gear = []
            for att in gear_atts:
                taken_gear.append(take_mail_item_verified(backend, char_guid, mb_guid, att, report['mail_takes'], save))

            if taken_gear and not args.no_equip:
                st = safe(backend, char_guid)
                cur_lv = int((st.get('self') or {}).get('level') or db_before.get('level') or 1)
                equip_plan, deferred = plan_equipment_slots(
                    taken_gear,
                    item_meta,
                    player_level=cur_lv,
                    prefer_2h=not args.prefer_shield,
                    max_zero_req_ilvl_delta=args.max_zero_req_ilvl_delta,
                )
                report['deferred_equips'] = deferred
                save()
                for slot, grow in equip_plan:
                    equip_guid_to_slot(
                        backend, char_guid, grow['full_guid'], grow['entry'], slot,
                        report['gear_equips'], save,
                    )

        # Step D: Optional Food Vendor bulk buy (e.g. 3881 Grimtak)
        if milestones and (int(args.buy_food_count) > 0 or extra_food):
            if at_node != 'grimtak':
                walk('mailbox_to_grimtak')
                at_node = 'grimtak'
            fv_entry = int(milestones['npcs']['food_vendor']['entry'])
            buy_food_at_vendor(
                backend, char_guid, fv_entry,
                food_target_count=int(args.buy_food_count),
                preferred_food_id=args.preferred_food_id,
                extra_purchases=extra_food,
                report=report, save=save,
            )

        # Step E: Optional Return to RH Anchor [285.0, -4835.0, 10.31274]
        if milestones and not args.no_return:
            back_leg = f'{at_node}_to_rh_anchor'
            walk(back_leg)

        report['after_slots'] = all_equipped_slots(safe(backend, char_guid), char_guid)
        report['money_after'] = read_coinage(safe(backend, char_guid), char_guid)
        report['status'] = 'mail_equip_verified'
    except Exception as exc:
        report['status'] = 'failed'
        report['error'] = f'{type(exc).__name__}: {exc}'
        save()
        raise
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=0, checkpoint=save)
        report['finished_at'] = time.time()
        save()
        if lock_file is not None:
            lock_file.close()

    print(json.dumps({
        'run_id': report['run_id'],
        'status': report['status'],
        'mail_takes': len(report['mail_takes']),
        'mail_skipped': len(report['mail_skipped']),
        'bag_equips': len(report['bag_equips']),
        'gear_equips': len(report['gear_equips']),
        'deferred_equips': report['deferred_equips'],
        'purchases': len(report['purchases']),
        'money_after': report.get('money_after'),
        'elapsed_s': round(report['finished_at'] - report['started_at'], 1),
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
