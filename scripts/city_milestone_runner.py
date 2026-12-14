"""Single-session city milestone runner: talents + equip + class trainer + riding trainer.

Executes a sequence of verified Detour city legs and services in ONE login session
(avoiding redundant logins and wild-zone safe65 waits when resting in a capital city).
"""
import argparse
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
except ImportError:  # pragma: no cover
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_exit_recovery import finish_session
from agent_wow_session import PureNetworkBackend
from agent_wow_town_service import read_coinage
from corpse_recovery_run import configure_session_env, follow_detour_corridor
from train_warrior_once import buy_spell_verified, request_list, safe, select_next_trainable


def take_mail_items_at_mailbox(backend, char_guid, mailbox_entry, items, report_list, save):
    state = safe(backend, char_guid)
    matches = [o for o in state.get('visible_objects', []) if o.get('entry') == mailbox_entry]
    if not matches:
        raise RuntimeError(f'mailbox entry={mailbox_entry} not visible')
    here = list((backend.submitted_position or backend.observed_position)[:3])
    matches.sort(key=lambda o: math.dist(here, ((o.get('movement') or {}).get('position_xyzo') or here)[:3]))
    mb_guid = str(matches[0]['guid'])
    backend.rpc('bridge.mail_list', {'guid': mb_guid})
    time.sleep(0.6)
    taken = []
    for it in items:
        mail_id = int(it['mail_id'])
        low_guid = int(it['item_low_guid'])
        row = {'mailbox_guid': mb_guid, 'mail_id': mail_id, 'item_low_guid': low_guid, 'dispatched': True}
        report_list.append(row)
        save()
        reply = backend.rpc('bridge.mail_take_item', {
            'mailboxGuid': mb_guid,
            'mailId': mail_id,
            'itemLowGuid': low_guid,
        })
        row['reply'] = reply
        if 'error' in (reply or {}):
            raise RuntimeError(f'mail_take_item rejected: {reply}')
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            st = safe(backend, char_guid)
            found = [
                o for o in st.get('visible_objects', [])
                if str(o.get('owner_guid')) == str(char_guid) and (int(o['guid']) & 0xFFFFFFFF) == low_guid
            ]
            if found:
                row['confirmed'] = True
                row['full_guid'] = str(found[0]['guid'])
                taken.append(row['full_guid'])
                break
            time.sleep(0.2)
        else:
            raise RuntimeError(f'mail item take unconfirmed: mail={mail_id} low_guid={low_guid}')
        save()
    return {'mailbox_entry': mailbox_entry, 'mailbox_guid': mb_guid, 'taken_count': len(taken)}


def sell_replaced_at_vendor(backend, char_guid, vendor_entry, sell_entries, report_list, save):
    state = safe(backend, char_guid)
    matches = [o for o in state.get('visible_objects', []) if o.get('entry') == vendor_entry]
    if len(matches) != 1:
        raise RuntimeError(f'vendor entry={vendor_entry} not unique in view: {len(matches)}')
    vguid = str(matches[0]['guid'])
    backend.rpc('bridge.vendor_inventory', {'guid': vguid})
    time.sleep(0.5)
    sell_set = {int(e) for e in sell_entries}
    sold = []
    state = safe(backend, char_guid)
    eq_guids = set(equipped_slots(state, char_guid).values())
    targets = [
        o for o in state.get('visible_objects', [])
        if str(o.get('owner_guid')) == str(char_guid)
        and str(o.get('guid')) not in eq_guids
        and int(o.get('entry') or 0) in sell_set
    ]
    for obj in targets:
        iguid = str(obj['guid'])
        before = read_coinage(safe(backend, char_guid), char_guid)
        row = {'entry': int(obj['entry']), 'guid': iguid, 'money_before': before, 'dispatched': True}
        report_list.append(row)
        save()
        reply = backend.rpc('bridge.sell_item', {'vendorGuid': vguid, 'itemGuid': iguid, 'count': max(1, int(obj.get('stack_count') or 1))})
        row['reply'] = reply
        if 'error' in (reply or {}):
            raise RuntimeError(f'sell_item rejected for {iguid}: {reply}')
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            st = safe(backend, char_guid)
            after = read_coinage(st, char_guid)
            still = any(str(o.get('guid')) == iguid for o in st.get('visible_objects', []))
            if not still or (after is not None and before is not None and after > before):
                row['confirmed'] = True
                row['money_after'] = after
                sold.append(row['entry'])
                break
            time.sleep(0.15)
        else:
            raise RuntimeError(f'sell unconfirmed for {iguid}')
        save()
    return {'vendor_entry': vendor_entry, 'vendor_guid': vguid, 'sold_count': len(sold), 'sold_entries': sold}


def _events(backend, opcode, baseline):
    return [
        e for e in backend.drain()['event_log']
        if e.get('opcode') == opcode and e['sequence'] > baseline
    ]


def learn_talent_once(backend, char_guid, tid, rank, report_list, save):
    safe(backend, char_guid)
    baseline = backend.cursor
    entry = {'talent_id': tid, 'rank': rank, 'dispatched': True, 'epoch': time.time()}
    report_list.append(entry)
    save()
    reply = backend.rpc('bridge.learn_talent', {'talentId': tid, 'rank': rank})
    entry['reply'] = reply
    if 'error' in (reply or {}):
        raise RuntimeError(f'learn_talent RPC rejected for {tid}:{rank}: {reply}')
    deadline = time.monotonic() + 6.0
    got_info = False
    while time.monotonic() < deadline:
        if _events(backend, 0x4c0, baseline):
            got_info = True
            break
        time.sleep(0.15)
    entry['talents_info_ack'] = got_info
    save()
    if not got_info:
        raise RuntimeError(f'SMSG_TALENTS_INFO (0x4C0) not confirmed for {tid}:{rank}')
    time.sleep(0.2)


def equipped_slots(state, char_guid):
    fields = {}
    for ev in state.get('event_log') or ():
        if str(ev.get('guid')) == str(char_guid):
            fields.update(ev.get('fields') or {})
    out = {}
    for slot in range(19):
        lo = int(fields.get(str(324 + slot * 2), 0) or 0)
        hi = int(fields.get(str(325 + slot * 2), 0) or 0)
        out[slot] = str(lo | (hi << 32))
    return out


def equip_item_once(backend, char_guid, entry, slot, report_list, save):
    state = safe(backend, char_guid)
    eq = equipped_slots(state, char_guid)
    eq_guids = set(eq.values())
    cands = [
        o for o in state.get('visible_objects', [])
        if o.get('entry') == entry
        and str(o.get('owner_guid')) == str(char_guid)
        and str(o.get('guid')) not in eq_guids
    ]
    if not cands:
        # Check if already equipped in target slot
        cur = next((o for o in state.get('visible_objects', []) if str(o.get('guid')) == eq.get(slot)), None)
        if cur and cur.get('entry') == entry:
            report_list.append({'entry': entry, 'slot': slot, 'status': 'already_equipped', 'guid': cur['guid']})
            save()
            return
        raise RuntimeError(f'item entry={entry} not found in bags for slot={slot}')
    item_guid = str(cands[0]['guid'])
    row = {'entry': entry, 'slot': slot, 'guid': item_guid, 'dispatched': True}
    report_list.append(row)
    save()
    row['reply'] = backend.rpc('bridge.equip_item', {'itemGuid': item_guid, 'slot': slot})
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        st = safe(backend, char_guid)
        if equipped_slots(st, char_guid).get(slot) == item_guid:
            row['confirmed'] = True
            save()
            return
        time.sleep(0.2)
    raise RuntimeError(f'equip unconfirmed for entry={entry} slot={slot} guid={item_guid}')


def train_all_at_npc(backend, char_guid, trainer_entry, *, max_level=None, reserve=50, max_purchases=60, report, save):
    state = safe(backend, char_guid)
    matches = [o for o in state.get('visible_objects', []) if o.get('entry') == trainer_entry]
    if len(matches) != 1:
        raise RuntimeError(f'trainer entry={trainer_entry} not unique in view: {len(matches)}')
    trainer = matches[0]
    tguid = str(trainer['guid'])
    listing = request_list(backend, tguid)
    purchased = []
    for _ in range(max_purchases):
        money = read_coinage(safe(backend, char_guid), char_guid)
        if money is None:
            raise RuntimeError('unable to read player coinage')
        nxt = select_next_trainable(listing, money_copper=money, reserve=reserve, max_level=max_level)
        if nxt is None:
            break
        listing = buy_spell_verified(backend, tguid, nxt, self_guid=char_guid, report=report, save=save)
        purchased.append(int(nxt['spell']))
    return {'trainer_entry': trainer_entry, 'trainer_guid': tguid, 'purchased': purchased}


def _preflight_db_and_ps(char_guid, expected_start=None):
    win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
    db_gate = r'C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py'
    db = json.loads(subprocess.check_output(
        [win_py, '-B', db_gate, '--char-guid', str(char_guid)], text=True, timeout=15
    ))
    ps = subprocess.check_output(['ps', '-eo', 'args'], text=True)
    if (db['online'] or (int(db.get('flags') or 0) & ~32) != 0 or db['health'] <= 0
            or 'agent-wow-cli' in ps or 'netprobe_idle.py _hold' in ps
            or 'leveling_rectangle.py _worker' in ps):
        raise SystemExit(f'unsafe preflight: db={db}')
    if expected_start is not None and math.dist(db['position'][:3], expected_start[:3]) > 0.5:
        raise SystemExit(f"not at expected start {expected_start[:3]}: db_pos={db['position']}")
    return db


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run-id', required=True)
    ap.add_argument('--char-guid', default='9')
    ap.add_argument('--plan', type=Path, required=True, help='JSON plan with paths, talents, equips, trainers')
    args = ap.parse_args()

    plan_path = args.plan if args.plan.is_file() else (ROOT / args.plan)
    plan = json.loads(plan_path.read_text(encoding='utf-8'))

    report_path = ROOT / f'results/pure_network/city_milestone_{args.run_id}.json'
    if report_path.exists():
        raise SystemExit(f'report exists: {report_path}')

    db_before = _preflight_db_and_ps(args.char_guid, expected_start=plan.get('start'))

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
        'talents': [],
        'equips': [],
        'mail_takes': [],
        'purchases': [],
        'sales': [],
        'legs': [],
    }

    def save(*_):
        tmp = report_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(report_path)

    try:
        backend.open()
        safe(backend, char_guid)

        # 1. Spend talents first (0s walk)
        for item in (plan.get('talents') or []):
            learn_talent_once(backend, char_guid, int(item['talent_id']), int(item['rank']), report['talents'], save)

        # 2. Equip pre-trainer items (e.g. Mail gear & weapon)
        for eq in (plan.get('equips') or []):
            equip_item_once(backend, char_guid, int(eq['entry']), int(eq['slot']), report['equips'], save)

        # 3. Walk & train at each NPC stop in order
        for stop in (plan.get('trainer_stops') or []):
            pts = stop.get('path') or []
            if pts:
                moves, landed = follow_detour_corridor(
                    backend, pts, phase=f"city_{stop.get('name', 'leg')}",
                    require_alive=True, save_fn=save,
                )
                report['legs'].append({'name': stop.get('name'), 'chunks': len(moves), 'landed': landed})
                save()
            res = train_all_at_npc(
                backend, char_guid, int(stop['trainer_entry']),
                max_level=stop.get('max_level'),
                reserve=int(stop.get('reserve', 50)),
                report=report,
                save=save,
            )
            report['legs'].append({'trained': res})
            save()

        # 3b. Optional mailbox stops (walk to mailbox & take items)
        for mstop in (plan.get('mail_stops') or []):
            pts = mstop.get('path') or []
            if pts:
                moves, landed = follow_detour_corridor(
                    backend, pts, phase=f"city_{mstop.get('name', 'mail')}",
                    require_alive=True, save_fn=save,
                )
                report['legs'].append({'name': mstop.get('name'), 'chunks': len(moves), 'landed': landed})
                save()
            mres = take_mail_items_at_mailbox(
                backend, char_guid, int(mstop['mailbox_entry']), mstop.get('items') or [],
                report['mail_takes'], save,
            )
            report['legs'].append({'mail': mres})
            save()

        # 4. Equip post-trainer / post-mail items (e.g. Plate gear after learning 750 Plate Mail)
        for eq in (plan.get('post_equips') or []):
            equip_item_once(backend, char_guid, int(eq['entry']), int(eq['slot']), report['equips'], save)

        # 4b. Optional vendor sell stop (sell replaced old gear)
        for vstop in (plan.get('vendor_sell_stops') or []):
            pts = vstop.get('path') or []
            if pts:
                moves, landed = follow_detour_corridor(
                    backend, pts, phase=f"city_{vstop.get('name', 'vendor')}",
                    require_alive=True, save_fn=save,
                )
                report['legs'].append({'name': vstop.get('name'), 'chunks': len(moves), 'landed': landed})
                save()
            vres = sell_replaced_at_vendor(
                backend, char_guid, int(vstop['vendor_entry']), vstop.get('sell_entries') or [],
                report['sales'], save,
            )
            report['legs'].append({'vendor_sell': vres})
            save()

        # 5. Short 3s resting-zone settle check before logout
        for _ in range(3):
            safe(backend, char_guid)
            time.sleep(1.0)
        report['status'] = 'milestone_verified'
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
        'talents': len(report['talents']),
        'equips': len(report['equips']),
        'purchases': [p['spell'] for p in report['purchases']],
        'elapsed_s': round(report['finished_at'] - report['started_at'], 1),
    }, indent=2))


if __name__ == '__main__':
    main()
