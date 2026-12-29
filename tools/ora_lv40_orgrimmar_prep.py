"""Lv 40 Orgrimmar one-stop prep for Ora (GUID 14) in a single verified session:
1. Spend 4 warrior talents (27 -> 31/31: Two-Handed Weapon Spec 3/3 + Sweeping Strikes 1/1).
2. Train Plate Mail (750) + all Lv 38-40 warrior spells at 3353 Grezz Ragefist.
3. Learn Journeyman Riding (33391, 100%) at 4752 Kildar.
4. Buy & learn 100% Swift Gray Wolf (item 18798 -> spell 23252) at 3362 Ogunaro Wolfrunner.
5. At 3409 Zendo'jian: equip strict bag upgrades, sell replaced/unneeded loot to free bag space, repair.
6. At 195556 Mailbox: strictly collect ONLY --subject-filter "Level 40" mails (NEVER touch Level 50),
   equip Lv 40 Plate (7921 Pants, 7919 Gauntlets) & Lv 40 Weapon (7717 Ravager), keep Lv 41-42 gear in bags.
7. At 3409 Zendo'jian: sell replaced old gear (3843, 3483, 6975, 7920), repair all equipped to 1.0.
8. At 6929 Innkeeper Gryshka: buy Lv 35 food 4599 (Cured Ham Steak) to >=140 total (do NOT rebind hearthstone).
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import struct
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_exit_recovery import finish_session
from agent_wow_mount import dismount_if_mounted, extract_known_spells_from_state
from agent_wow_session import PureNetworkBackend
from agent_wow_town_service import carried_item_slots, parse_vendor_inventory, read_coinage
from city_milestone_runner import (
    _preflight_db_and_ps,
    equip_item_once,
    learn_talent_once,
    sell_replaced_at_vendor,
    train_all_at_npc,
)
from corpse_recovery_run import configure_session_env
from learn_riding_mount_once import (
    JOURNEYMAN_RIDING_SPELL,
    buy_and_learn_mount_at_vendor,
    find_nearest_anchor,
    learn_riding_skill_at_trainer,
    resolve_npc_anchor,
    walk_between_anchors,
)
from mail_equip_once import (
    equip_guid_to_slot,
    filter_safe_mails,
    request_mail_list,
    take_mail_item_verified,
    take_mail_money_verified,
)
from repair_equipped_once import snapshot
from train_warrior_once import safe

PLATE_MAIL_SPELL = 750
SWIFT_GRAY_WOLF_ITEM = 18798
SWIFT_GRAY_WOLF_SPELL = 23252
FOOD_4599 = 4599

# 4 new talent points (27 -> 31/31): Arms 19 -> 23 (+8 Fury = 31)
# Note: Mortal Strike (Row 6) requires 30 pts in Arms; with 19 in Arms now, these 4 points unlock Row 4
# with Two-Handed Weapon Specialization 3/3 (+6% all 2H dmg) + Sweeping Strikes 1/1 (used by warrior_combat.py).
TALENT_PLAN = [
    (136, 0),  # Two-Handed Weapon Specialization R1/3
    (136, 1),  # Two-Handed Weapon Specialization R2/3
    (136, 2),  # Two-Handed Weapon Specialization R3/3
    (133, 0),  # Sweeping Strikes 1/1 (12328)
]

# Strict upgrades already in bags (replacing empty slots or Lv 2-6 white armor with 0 stats)
BAG_UPGRADES = [
    (12030, 1),   # Jet Chain -> Neck (currently empty)
    (12009, 10),  # Tundra Ring -> Finger1 (currently empty)
    (15571, 5),   # Marauder's Belt -> Waist (replaces Lv6 2851 Copper Chain Belt)
    (7461, 8),    # Knight's Bracers -> Wrists (replaces Lv2 2853 Copper Bracers)
    (7474, 14),   # Regal Cloak -> Back (replaces Lv3 4658 Warrior's Cloak)
]

# Equippable Lv 40 items from Level 40 Armor (mail 48) + Level 40 Weapon (mail 49)
# Keep 7931 (ReqLv41), 7932 (ReqLv42), 7933 (ReqLv42), 7934 (ReqLv42) safely in bags!
MAIL_EQUIP_PLAN = [
    (7921, 6),   # Heavy Mithril Pants (Plate, ReqLv40) -> Legs
    (7919, 9),   # Heavy Mithril Gauntlet (Plate, ReqLv40) -> Hands
    (7717, 15),  # Ravager (2H Axe, ReqLv37) -> MainHand
]

# Protected items that must NEVER be sold
PROTECTED_ENTRIES = frozenset({
    6948,   # Hearthstone
    4599,   # Cured Ham Steak
    3771,   # Wild Hog Shank
    7931,   # Mithril Coif (Lv41)
    7932,   # Mithril Scale Shoulders (Lv42)
    7933,   # Heavy Mithril Boots (Lv42 Plate)
    7934,   # Heavy Mithril Helm (Lv42 Plate)
    7919,   # Heavy Mithril Gauntlet (Lv40 Plate)
    7921,   # Heavy Mithril Pants (Lv40 Plate)
    7717,   # Ravager
    18796, 18797, 18798,  # 100% Swift Wolf mounts
    7131, 11407,          # Quest items
})

# Unneeded bag clutter + replaced Lv2-6 white gear to sell BEFORE mail pickup (frees >=25 slots)
PRE_MAIL_SELL_ENTRIES = [
    2851, 2853, 4658,        # Replaced Lv2-6 white belt/bracers/cloak
    1725, 857,               # Surplus small bags (Ora has 4x 16-slot Mooncloth Bags)
    6308, 17056,             # Raw catfish, light feathers
    15892, 14608, 15569, 12997,  # Shields (2H warrior)
    14583, 9826, 14397, 14197, 9885, 6611, 9848, 14578, 7443,  # Cloth/leather drops
    15539, 15581, 15562, 15565, 7133,  # Unused mail drops
    3042, 13136, 15285, 13041,         # Unused guns/bows/1H sword
    12019, 12040,                      # Inferior spare necks
]

# Replaced old gear after equipping Lv 40 mail items
POST_MAIL_SELL_ENTRIES = [
    3843,  # Golden Scale Leggings (replaced by 7921 Heavy Mithril Pants)
    3483,  # Silvered Bronze Gauntlets (replaced by 7919 Heavy Mithril Gauntlet)
    6975,  # Whirlwind Axe (replaced by 7717 Ravager)
    7920,  # Mithril Scale Pants (inferior mail legs from mail 48)
]


def count_item_in_bags(state, self_guid, item_entry):
    by_guid = {str(o.get('guid')): o for o in state.get('visible_objects', [])}
    total = 0
    rows, _ = carried_item_slots(state, str(self_guid))
    for _, _, ig in rows:
        obj = by_guid.get(str(ig))
        if obj and int(obj.get('entry') or 0) == int(item_entry):
            total += int(obj.get('stack_count') or 1)
    return total


def repair_all_damaged_at_vendor(backend, char_guid, vendor_entry, report_list, save_fn):
    st = safe(backend, char_guid)
    vendors = [o for o in st.get('visible_objects', []) if int(o.get('entry') or 0) == int(vendor_entry)]
    if len(vendors) != 1:
        raise RuntimeError(f'repair vendor entry={vendor_entry} not uniquely visible: {len(vendors)}')
    vguid = str(vendors[0]['guid'])
    baseline = backend.cursor
    reply = backend.rpc('bridge.vendor_inventory', {'guid': vguid})
    if isinstance(reply, dict) and 'error' in reply:
        raise RuntimeError(f'vendor_inventory rejected: {reply}')
    time.sleep(0.5)
    st = safe(backend, char_guid)
    snap = snapshot(st, self_guid=char_guid)
    damaged = [
        i for i in snap['equipped']
        if i['maximum_transmitted'] and 0 <= i['durability'] < i['max_durability']
    ]
    repaired = []
    for item in damaged:
        before_money = read_coinage(safe(backend, char_guid), char_guid)
        row = {
            'slot': item['slot'],
            'entry': item['entry'],
            'guid': item['guid'],
            'durability_before': item['durability'],
            'max_durability': item['max_durability'],
            'money_before': before_money,
            'dispatched': True,
        }
        report_list.append(row)
        save_fn()
        r = backend.rpc('bridge.repair_item', {'vendorGuid': vguid, 'itemGuid': item['guid']})
        row['reply'] = r
        if isinstance(r, dict) and 'error' in r:
            raise RuntimeError(f'repair_item rejected: {r}')
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            time.sleep(0.2)
            after_snap = snapshot(safe(backend, char_guid), self_guid=char_guid)
            obs = next((x for x in after_snap['equipped'] if x['guid'] == item['guid']), None)
            if obs and obs['current_transmitted'] and obs['durability'] == item['max_durability']:
                row['confirmed'] = True
                row['durability_after'] = obs['durability']
                row['money_after'] = after_snap['money']
                repaired.append(item['entry'])
                break
        else:
            raise RuntimeError(f'repair unconfirmed for {item["guid"]}')
        save_fn()
    return {'vendor_entry': vendor_entry, 'damaged_count': len(damaged), 'repaired_entries': repaired}


def buy_item_to_target(backend, char_guid, vendor_entry, item_entry, target_count, report, save_fn):
    st = safe(backend, char_guid)
    here = list((backend.submitted_position or backend.observed_position)[:3])
    vendors = [
        o for o in st.get('visible_objects', [])
        if int(o.get('entry') or 0) == int(vendor_entry)
        and math.dist(here, ((o.get('movement') or {}).get('position_xyzo') or here)[:3]) <= 8.0
    ]
    if not vendors:
        raise RuntimeError(f'vendor entry={vendor_entry} not visible within 8yd of {here}')
    vendor = min(vendors, key=lambda o: math.dist(here, o['movement']['position_xyzo'][:3]))
    vguid = str(vendor['guid'])
    b0 = backend.cursor
    inv_reply = backend.rpc('bridge.vendor_inventory', {'guid': vguid})
    if isinstance(inv_reply, dict) and 'error' in inv_reply:
        raise RuntimeError(f'vendor_inventory rejected: {inv_reply}')
    offers = None
    inv_deadline = time.monotonic() + 8.0
    while time.monotonic() < inv_deadline:
        st_inv = safe(backend, char_guid)
        for ev in reversed(st_inv.get('event_log', [])):
            if int(ev.get('sequence') or 0) <= b0:
                break
            if ev.get('opcode') == 0x19F and ev.get('payload_base64'):
                gid, rows = parse_vendor_inventory(base64.b64decode(ev['payload_base64']))
                if gid == vguid:
                    offers = rows
                    break
        if offers is not None:
            break
        time.sleep(0.15)
    if offers is None:
        raise RuntimeError(f'SMSG_LIST_INVENTORY not received for vendor {vendor_entry}')
    offer = next((r for r in offers if int(r.get('item') or 0) == int(item_entry)), None)
    if not offer:
        raise RuntimeError(f'item {item_entry} not sold by vendor {vendor_entry}')

    buy_count = max(1, int(offer.get('buy_count') or 1))
    price = int(offer.get('price') or 0)
    slot = int(offer['slot'])
    cur = count_item_in_bags(safe(backend, char_guid), char_guid, item_entry)
    rec = {
        'vendor_entry': vendor_entry,
        'vendor_guid': vguid,
        'item': item_entry,
        'buy_count': buy_count,
        'price_per_pack': price,
        'count_before': cur,
        'target_count': target_count,
        'packs_bought': 0,
    }
    report['food_purchase'] = rec
    save_fn()

    while cur < target_count:
        st = safe(backend, char_guid)
        before_money = read_coinage(st, char_guid)
        if before_money is None or before_money - price < 50000:
            raise RuntimeError(f'insufficient copper: {before_money}')
        baseline = backend.cursor
        reply = backend.rpc('bridge.buy_item', {
            'vendorGuid': vguid,
            'item': int(item_entry),
            'vendorSlot': slot,
            'count': 1,
        })
        if isinstance(reply, dict) and 'error' in reply:
            raise RuntimeError(f'buy_item rejected: {reply}')
        deadline = time.monotonic() + 5.0
        confirmed = False
        while time.monotonic() < deadline:
            time.sleep(0.12)
            st = safe(backend, char_guid)
            pkt_ok = False
            for ev in st.get('event_log', []):
                if int(ev.get('sequence') or 0) <= baseline:
                    continue
                if ev.get('opcode') in (0x1A5, 0x112):
                    raise RuntimeError(f'buy failed opcode={hex(ev.get("opcode"))}')
                if ev.get('opcode') == 0x1A4 and ev.get('payload_base64'):
                    data = base64.b64decode(ev['payload_base64'])
                    if len(data) == 20:
                        vg, vs, _, cnt = struct.unpack('<QIiI', data)
                        if str(vg) == vguid and vs == slot and cnt == 1:
                            pkt_ok = True
            after_money = read_coinage(st, char_guid)
            new_cur = count_item_in_bags(st, char_guid, item_entry)
            if pkt_ok and after_money == before_money - price and new_cur >= cur + buy_count:
                cur = new_cur
                rec['packs_bought'] += 1
                rec['count_after'] = cur
                confirmed = True
                break
        if not confirmed:
            raise RuntimeError(f'buy pack unconfirmed after 5s (cur={cur})')
        save_fn()
    rec['count_after'] = cur
    rec['status'] = 'ok'
    save_fn()
    return rec


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run-id', default='ora_lv40_org_prep_20261229')
    ap.add_argument('--char-guid', default='14')
    ap.add_argument('--food-target', type=int, default=140)
    ap.add_argument('--food-only', action='store_true', help='Only walk to Innkeeper 6929 and buy 4599 food to target')
    args = ap.parse_args()

    milestones = json.loads((ROOT / 'data/towns/orgrimmar_milestones.json').read_text(encoding='utf-8'))
    report_path = ROOT / f'results/pure_network/lv40_org_prep_{args.run_id}.json'
    if report_path.exists():
        raise SystemExit(f'report already exists: {report_path}')

    db_before = _preflight_db_and_ps(args.char_guid)

    lock_file = None
    if fcntl is not None:
        lock_path = ROOT / '.cache/level15_chain.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open('a+')
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    os.environ.setdefault('AGENT_WOW_CLI', '/home/wowlab/wow-research/agent-wow-cli-ping35')
    os.environ.setdefault('AGENT_WOW_BRIDGE_DIR', '/home/wowlab/wow-research/bridge-151077-ping35')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ID', '1')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ADDRESS', '127.0.0.1:8085')
    os.environ.setdefault('AGENT_WOW_MMAPS', '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')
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
        'talents': [],
        'purchases': [],
        'bag_equips': [],
        'mail_money': [],
        'mail_takes': [],
        'mail_skipped': [],
        'mail_equips': [],
        'sales': [],
        'repairs': [],
    }

    def save(*_):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = report_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
        tmp.replace(report_path)

    try:
        backend.open()
        st0 = safe(backend, char_guid)
        if (st0.get('self') or {}).get('mounted'):
            dismount_if_mounted(backend, reason='org_prep_start')
            st0 = safe(backend, char_guid)
        report['before'] = snapshot(st0, self_guid=char_guid)
        cur_pos = backend.submitted_position or backend.observed_position
        current_anchor, snap_dist = find_nearest_anchor(milestones, cur_pos, max_dist=12.0)
        report['start_anchor'] = current_anchor
        report['start_snap_yd'] = snap_dist
        save()

        npcs = milestones['npcs']

        def goto(npc_key):
            nonlocal current_anchor
            target_anchor = resolve_npc_anchor(milestones, npc_key)
            current_anchor = walk_between_anchors(
                backend, milestones, current_anchor, target_anchor,
                report_legs=report['legs'], save_fn=save,
            )

        if not args.food_only:
            # 1. Spend 4 warrior talents (27 -> 31/31) right at Orgrimmar Inn
            for tid, rank in TALENT_PLAN:
                learn_talent_once(backend, char_guid, tid, rank, report['talents'], save)

            # 2. Warrior trainer (3353 Grezz Ragefist): Plate Mail 750 + all Lv 38-40 warrior spells
            goto('warrior_trainer')
            report['warrior_training'] = train_all_at_npc(
                backend, char_guid, int(npcs['warrior_trainer']['entry']),
                max_level=40, reserve=700000, report=report, save=save,
            )
            known_after_train = extract_known_spells_from_state(safe(backend, char_guid))
            if PLATE_MAIL_SPELL not in known_after_train:
                raise RuntimeError(f'Plate Mail (750) not confirmed in known spells after training!')
            report['plate_mail_verified'] = True
            save()

            # 3. Riding trainer (4752 Kildar): Journeyman Riding (33391, 100%, 50g)
            goto('riding_trainer')
            report['riding'] = learn_riding_skill_at_trainer(
                backend, char_guid, int(npcs['riding_trainer']['entry']),
                riding_spell=JOURNEYMAN_RIDING_SPELL,
                reserve_copper=150000,
                report=report,
                save_fn=save,
            )
            save()

            # 4. Mount vendor (3362 Ogunaro Wolfrunner): buy & learn 100% Swift Gray Wolf (18798 -> 23252)
            goto('mount_vendor')
            report['mount'] = buy_and_learn_mount_at_vendor(
                backend, char_guid, int(npcs['mount_vendor']['entry']),
                mount_item_entry=SWIFT_GRAY_WOLF_ITEM,
                reserve_copper=50000,
                save_fn=save,
            )
            save()

            # 5. Repair/sell vendor (3409 Zendo'jian): equip strict bag upgrades + sell clutter to free space
            goto('vendor')
            for entry, slot in BAG_UPGRADES:
                equip_item_once(backend, char_guid, entry, slot, report['bag_equips'], save)
            safe_pre_sell = [e for e in PRE_MAIL_SELL_ENTRIES if e not in PROTECTED_ENTRIES]
            report['pre_mail_sales'] = sell_replaced_at_vendor(
                backend, char_guid, int(npcs['vendor']['entry']),
                safe_pre_sell, report['sales'], save,
            )
            report['pre_mail_repair'] = repair_all_damaged_at_vendor(
                backend, char_guid, int(npcs['vendor']['entry']), report['repairs'], save,
            )
            save()

            # 6. Mailbox (195556): STRICT --subject-filter "Level 40" ONLY (NEVER touch Level 50!)
            goto('mailbox')
            mb_entry = int(npcs['mailbox']['entry'])
            mb_guid, mail_list = request_mail_list(backend, char_guid, mb_entry)
            safe_mails, skipped = filter_safe_mails(
                mail_list['mails'],
                subject_filters=('Level 40',),
                allow_all_subjects=False,
            )
            # Hard iron-rule guard: verify zero Level 50 mails in safe_mails
            for m in safe_mails:
                if 'level 50' in (m.get('subject') or '').lower():
                    raise RuntimeError(f'SAFETY VIOLATION: Level 50 mail matched filter: {m}')
            report['mailbox_guid'] = mb_guid
            report['mail_count_raw'] = mail_list['mail_count']
            report['mail_safe_subjects'] = [(m.get('mail_id'), m.get('subject')) for m in safe_mails]
            report['mail_skipped'] = skipped
            save()

            taken_by_entry = {}
            for m in safe_mails:
                if int(m.get('money') or 0) > 0:
                    take_mail_money_verified(backend, char_guid, mb_guid, m, report['mail_money'], save)
                for att in m.get('attachments') or ():
                    row_in = dict(att, mail_id=m['mail_id'], subject=m.get('subject', ''))
                    taken = take_mail_item_verified(backend, char_guid, mb_guid, row_in, report['mail_takes'], save)
                    taken_by_entry[int(taken['entry'])] = taken

            # Equip Lv 40 Plate (7921 Pants, 7919 Gauntlet) & Lv 40 Weapon (7717 Ravager)
            for entry, slot in MAIL_EQUIP_PLAN:
                if entry in taken_by_entry:
                    equip_guid_to_slot(
                        backend, char_guid, taken_by_entry[entry]['full_guid'], entry, slot,
                        report['mail_equips'], save,
                    )
                else:
                    equip_item_once(backend, char_guid, entry, slot, report['mail_equips'], save)
            save()

            # 7. Back to 3409 Zendo'jian (19 yd): sell replaced old gear + final repair to 1.0
            goto('vendor')
            safe_post_sell = [e for e in POST_MAIL_SELL_ENTRIES if e not in PROTECTED_ENTRIES]
            report['post_mail_sales'] = sell_replaced_at_vendor(
                backend, char_guid, int(npcs['vendor']['entry']),
                safe_post_sell, report['sales'], save,
            )
            report['post_mail_repair'] = repair_all_damaged_at_vendor(
                backend, char_guid, int(npcs['vendor']['entry']), report['repairs'], save,
            )
            save()

        # 8. Return to 6929 Innkeeper Gryshka: buy Lv 35 food 4599 to >= food_target (NO hearth rebind!)
        goto('innkeeper')
        buy_item_to_target(
            backend, char_guid, int(npcs['innkeeper']['entry']),
            FOOD_4599, int(args.food_target), report, save,
        )
        time.sleep(0.5)
        st_end = safe(backend, char_guid)
        report['after'] = snapshot(st_end, self_guid=char_guid)
        report['final_food_4599'] = count_item_in_bags(st_end, char_guid, FOOD_4599)
        report['end_anchor'] = current_anchor
        report['status'] = 'lv40_org_prep_verified'
    except Exception as exc:
        report['status'] = 'failed'
        report['error'] = f'{type(exc).__name__}: {exc}'
        save()
    finally:
        try:
            finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=25.0, checkpoint=save)
        except Exception as exc:
            report['exit_error'] = repr(exc)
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
        'status': report['status'],
        'talents_learned': len(report['talents']),
        'spells_trained': [p['spell'] for p in report['purchases'] if p.get('confirmed')],
        'plate_mail_verified': report.get('plate_mail_verified'),
        'riding': report.get('riding'),
        'mount': report.get('mount'),
        'mail_safe_subjects': report.get('mail_safe_subjects'),
        'mail_takes': [x['entry'] for x in report['mail_takes']],
        'mail_skipped_count': len(report['mail_skipped']),
        'bag_equips': [(x['entry'], x['slot']) for x in report['bag_equips']],
        'mail_equips': [(x['entry'], x['slot']) for x in report['mail_equips']],
        'pre_mail_sold': (report.get('pre_mail_sales') or {}).get('sold_count'),
        'post_mail_sold': (report.get('post_mail_sales') or {}).get('sold_entries'),
        'final_food_4599': report.get('final_food_4599'),
        'hp_before': (report.get('before') or {}).get('self'),
        'hp_after': (report.get('after') or {}).get('self'),
        'error': report.get('error'),
    }, ensure_ascii=False, indent=2))
    if report['status'] != 'lv40_org_prep_verified':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
