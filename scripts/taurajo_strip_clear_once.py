"""Walk Ora (guid 14) safely from Far Watch to Camp Taurajo, unequip slots 0..18, sell all gear/junk,
destroy unsellable non-food items via verified CMSG_DESTROYITEM (0x111), and park at Camp Taurajo Mailbox.

Strictly preserves Hearthstone (6948), food (117/2287/3770), and equipped bags (19..22).
Uses live visible_objects hostile/patrol watchdog (including Alliance Outrunners 5797..5800) before every chunk.
"""
import argparse
import base64
import json
import math
import os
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
from agent_wow_rectangle_return import return_chunks
from agent_wow_session import PureNetworkBackend
from agent_wow_surface import expected_solved_endpoint, send_solved_follow_path
from agent_wow_surface_plan import load_faction_table
from agent_wow_town_service import carried_item_slots, parse_vendor_inventory, read_coinage
from corpse_recovery_run import _current_pos3, configure_session_env
from leveling_ops import query_map_spawns
from mail_equip_once import _events, all_equipped_slots, query_item_templates
from train_warrior_once import safe


KEEP_ENTRIES = {
    6948,  # Hearthstone
    117,   # Tough Jerky
    2287,  # Haunch of Meat
    3770,  # Mutton Chop
}
OUTRUNNER_ENTRIES = {5797, 5798, 5799, 5800}
TAURAJO_VENDOR_ENTRY = 10380  # Sanuye Runetotem (Vendor + Repair)
TAURAJO_MAILBOX_ENTRY = 153578


def build_hostile_entry_table():
    spawns = query_map_spawns(1)
    factions = load_faction_table()
    hostile = {}
    for s in spawns:
        f = factions.get(s['faction'])
        is_hostile = bool(f and s.get('type') != 8 and (f[5] & 5 or 2 in f[6:10]))
        if is_hostile or int(s['entry']) in OUTRUNNER_ENTRIES:
            e = int(s['entry'])
            prev = hostile.get(e)
            lv = int(s.get('max') or 20)
            if prev is None or lv > prev['max_level']:
                hostile[e] = {'name': s.get('name', str(e)), 'max_level': lv}
    for e in OUTRUNNER_ENTRIES:
        hostile.setdefault(e, {'name': f'AllianceOutrunner_{e}', 'max_level': 25})
    return hostile


def _nearest_visible_hostiles(state, target_pts, hostile_entries, player_level):
    """Return list of visible live hostile creatures threatening any point in target_pts."""
    threats = []
    for obj in (state or {}).get('visible_objects') or ():
        if obj.get('type_id') != 3:
            continue
        if (obj.get('health') or 0) <= 0:
            continue
        entry = int(obj.get('entry') or 0)
        if entry not in hostile_entries:
            continue
        pos = ((obj.get('movement') or {}).get('position_xyzo') or ())[:3]
        if len(pos) < 3:
            continue
        mob_lv = max(int(obj.get('level') or 0), int(hostile_entries[entry]['max_level']))
        aggro_r = max(20.0, min(45.0, 20.0 + (mob_lv - int(player_level))))
        guard_r = aggro_r + (20.0 if entry in OUTRUNNER_ENTRIES else 5.0)
        min_d = min(math.dist(pos, pt[:3]) for pt in target_pts)
        if min_d <= guard_r:
            threats.append({
                'guid': str(obj.get('guid')),
                'entry': entry,
                'name': hostile_entries[entry]['name'],
                'level': mob_lv,
                'pos': [round(float(v), 2) for v in pos],
                'dist_to_path': round(min_d, 2),
                'aggro_r': aggro_r,
                'guard_r': guard_r,
            })
    threats.sort(key=lambda t: t['dist_to_path'])
    return threats


def walk_leg_guarded(
    backend,
    char_guid,
    corridor_xyz,
    *,
    phase,
    hostile_entries,
    player_level,
    report,
    save_fn,
    max_segment=12.0,
    max_total=24.0,
):
    state = safe(backend, char_guid)
    here = _current_pos3(backend, state)
    target_end = [float(v) for v in corridor_xyz[-1][:3]]
    if math.dist(here, target_end) <= 0.35:
        return {'name': phase, 'chunks': 0, 'landed': here, 'skipped': 'already_at_end'}

    # If starting partway along corridor (resume), trim prefix up to nearest point
    best_idx = min(range(len(corridor_xyz)), key=lambda i: math.dist(here, corridor_xyz[i][:3]))
    if math.dist(here, corridor_xyz[best_idx][:3]) > 8.0:
        raise RuntimeError(f'{phase}: start pos {here} too far ({math.dist(here, corridor_xyz[best_idx][:3]):.2f} yd) from corridor')
    sub_corridor = [here] + corridor_xyz[best_idx + 1:] if best_idx + 1 < len(corridor_xyz) else [here, target_end]

    pts = [dict(zip('xyz', p[:3])) for p in sub_corridor]
    chunks = return_chunks(pts, here, target_end, max_segment=max_segment, max_total=max_total)
    moves_count = 0
    holds = []
    min_hp = int((state.get('self') or {}).get('health') or 0)
    combat_seen = False

    idx = 0
    while idx < len(chunks):
        chunk = chunks[idx]
        # Look ahead across next 4 chunks (~95 yd) for patrols / wandering hostiles
        lookahead_pts = []
        for c in chunks[idx:idx + 4]:
            for wp in c:
                lookahead_pts.append([float(wp['x']), float(wp['y']), float(wp['z'])])

        wait_start = None
        while True:
            state = safe(backend, char_guid)
            me = state['self']
            here = _current_pos3(backend, state)
            hp = int(me.get('health') or 0)
            if hp < min_hp:
                min_hp = hp
            if me.get('ghost') or hp <= 0:
                raise RuntimeError(f'{phase} chunk {idx}: player died (hp={hp})')
            if me.get('in_combat'):
                combat_seen = True
                raise RuntimeError(f'{phase} chunk {idx}: entered combat at {here} (hp={hp}); aborting safely')

            threats = _nearest_visible_hostiles(state, lookahead_pts, hostile_entries, player_level)
            if not threats:
                if wait_start is not None:
                    holds.append({'chunk': idx, 'waited_s': round(time.monotonic() - wait_start, 1), 'resolved': True})
                    report.setdefault('patrol_holds', []).append(holds[-1])
                    save_fn()
                break

            # Check if a threat is closing in on our current standing spot
            here_threats = _nearest_visible_hostiles(state, [here], hostile_entries, player_level)
            if wait_start is None:
                wait_start = time.monotonic()
                print(f'[{phase} chunk {idx}/{len(chunks)}] HOLD for threat: {threats[0]}', flush=True)
            if here_threats and here_threats[0]['dist_to_path'] <= here_threats[0]['aggro_r'] + 14.0:
                if idx >= 1:
                    # Retreat 1 chunk backward along our already-cleared corridor (7 yd/s > patrol speed)
                    rev_chunk = list(reversed(chunks[idx - 1]))
                    print(f'[{phase} chunk {idx}] Threat closing ({here_threats[0]}); stepping back 1 chunk', flush=True)
                    reply, _ = send_solved_follow_path(
                        backend, rev_chunk, run=True, origin=here, drain_between_chunks_fn=backend.drain,
                    )
                    land = (reply.get('result') or {}).get('submittedPosition')
                    if land:
                        actual = [float(land[0]), float(land[1]), float(land[2])]
                        backend.submitted_position = actual
                        backend.current_position = actual
                        idx -= 1
                        chunk = chunks[idx]
                        lookahead_pts = [
                            [float(wp['x']), float(wp['y']), float(wp['z'])]
                            for c in chunks[idx:idx + 4] for wp in c
                        ]
                        time.sleep(2.0)
                        continue
                raise RuntimeError(f'{phase} chunk {idx}: threat too close to standing spot: {here_threats[0]}')
            if time.monotonic() - wait_start > 240.0:
                raise RuntimeError(f'{phase} chunk {idx}: threat did not clear after 240s: {threats[0]}')
            time.sleep(2.0)

        reply, solved_info = send_solved_follow_path(
            backend, chunk, run=True, origin=here, drain_between_chunks_fn=backend.drain,
        )
        land = (reply.get('result') or {}).get('submittedPosition')
        if not land:
            raise RuntimeError(f'{phase} chunk {idx} rejected: {reply}')
        actual = [float(land[0]), float(land[1]), float(land[2])]
        backend.submitted_position = actual
        backend.current_position = actual
        if hasattr(backend, 'position_context'):
            backend.position_context.submitted(land, backend.cursor, f'{phase}_{idx}', time.monotonic())
        state = safe(backend, char_guid)
        me = state['self']
        hp = int(me.get('health') or 0)
        if hp < min_hp:
            min_hp = hp
        expected_end = expected_solved_endpoint(chunk[-1], solved_info)
        err = round(math.dist(actual, expected_end), 4)
        moves_count += 1
        if idx % 10 == 0 or idx == len(chunks) - 1:
            print(f'[{phase}] chunk {idx + 1}/{len(chunks)} pos={[round(v, 1) for v in actual]} hp={hp} err={err}', flush=True)
            report['progress'] = {'phase': phase, 'chunk': idx + 1, 'total': len(chunks), 'pos': actual, 'hp': hp}
            save_fn()
        if err > 0.25:
            raise RuntimeError(f'{phase} partial landing at chunk {idx}: err={err}')
        if me.get('ghost') or hp <= 0:
            raise RuntimeError(f'{phase} died at chunk {idx}')
        idx += 1

    return {
        'name': phase,
        'chunks': moves_count,
        'landed': _current_pos3(backend, safe(backend, char_guid)),
        'min_hp': min_hp,
        'holds': len(holds),
        'combat_seen': combat_seen,
    }


def is_kept_item(entry, info):
    if int(entry) in KEEP_ENTRIES:
        return True
    # Also keep any consumable food (class 0, subclass 5) just in case
    if info and int(info.get('class', -1)) == 0 and int(info.get('subclass', -1)) == 5:
        return True
    return False


def open_vendor(backend, char_guid, vendor_entry):
    state = safe(backend, char_guid)
    matches = [o for o in state.get('visible_objects', []) if o.get('entry') == vendor_entry]
    if not matches:
        raise RuntimeError(f'vendor entry={vendor_entry} not visible')
    here = _current_pos3(backend, state)
    matches.sort(key=lambda o: math.dist(here, ((o.get('movement') or {}).get('position_xyzo') or here)[:3]))
    vguid = str(matches[0]['guid'])
    baseline = backend.cursor
    reply = backend.rpc('bridge.vendor_inventory', {'guid': vguid})
    if isinstance(reply, dict) and 'error' in reply:
        raise RuntimeError(f'vendor_inventory rejected: {reply}')
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        for ev in _events(backend, 0x19f, baseline):
            vg, _rows = parse_vendor_inventory(base64.b64decode(ev['payload_base64']))
            if vg == vguid:
                return vguid
        time.sleep(0.15)
    raise RuntimeError(f'SMSG_LIST_INVENTORY timeout for vendor={vendor_entry}')


def sell_carried_non_kept(backend, char_guid, vguid, report, save_fn):
    """Sell all carried non-kept items with SellPrice > 0. Returns list of unsellable/rejected GUIDs."""
    state = safe(backend, char_guid)
    slots, _ = carried_item_slots(state, char_guid)
    by_g = {str(o.get('guid')): o for o in state.get('visible_objects', [])}
    items = []
    for bag, slot, iguid in slots:
        obj = by_g.get(str(iguid))
        if obj and int(obj.get('entry') or 0) > 0:
            items.append((int(bag), int(slot), str(iguid), int(obj['entry']), max(1, int(obj.get('stack_count') or 1))))
    meta = query_item_templates([e for _, _, _, e, _ in items]) if items else {}
    rejected = []

    for bag, slot, iguid, entry, count in items:
        info = meta.get(entry) or {}
        if is_kept_item(entry, info):
            continue
        if int(info.get('sell_price') or 0) <= 0:
            rejected.append({'bag': bag, 'slot': slot, 'guid': iguid, 'entry': entry, 'name': info.get('name', str(entry)), 'reason': 'sell_price_zero'})
            continue
        before = read_coinage(safe(backend, char_guid), char_guid)
        row = {
            'entry': entry,
            'name': info.get('name', str(entry)),
            'guid': iguid,
            'bag': bag,
            'slot': slot,
            'count': count,
            'money_before': before,
            'dispatched': True,
        }
        report['sales'].append(row)
        save_fn()
        reply = backend.rpc('bridge.sell_item', {'vendorGuid': vguid, 'itemGuid': iguid, 'count': count})
        row['reply'] = reply
        if isinstance(reply, dict) and 'error' in reply:
            row['confirmed'] = False
            row['reason'] = 'rpc_error'
            rejected.append({'bag': bag, 'slot': slot, 'guid': iguid, 'entry': entry, 'name': info.get('name', str(entry)), 'reason': 'rpc_error'})
            save_fn()
            continue
        dl = time.monotonic() + 5.0
        sold_ok = False
        while time.monotonic() < dl:
            st = safe(backend, char_guid)
            cur_guids = {str(r[2]) for r in carried_item_slots(st, char_guid)[0]}
            if iguid not in cur_guids:
                row['money_after'] = read_coinage(st, char_guid)
                row['confirmed'] = True
                sold_ok = True
                save_fn()
                break
            time.sleep(0.15)
        if not sold_ok:
            row['confirmed'] = False
            row['reason'] = 'vendor_rejected_or_timeout'
            rejected.append({'bag': bag, 'slot': slot, 'guid': iguid, 'entry': entry, 'name': info.get('name', str(entry)), 'reason': 'vendor_rejected_or_timeout'})
            save_fn()
    return rejected


def unequip_all_gear(backend, char_guid, report, save_fn):
    """Unequip all occupied equipment slots 0..18 via verified CMSG_AUTOSTORE_BAG_ITEM (0x10B)."""
    state = safe(backend, char_guid)
    eq = all_equipped_slots(state, char_guid)
    by_g = {str(o.get('guid')): o for o in state.get('visible_objects', [])}
    for slot in range(19):
        iguid = eq.get(slot, '0')
        if not iguid or iguid == '0':
            continue
        obj = by_g.get(str(iguid)) or {}
        entry = int(obj.get('entry') or 0)
        row = {'slot': slot, 'guid': str(iguid), 'entry': entry, 'dispatched': True}
        report['unequips'].append(row)
        save_fn()
        unequipped = False
        for dst_bag in (255, 22, 21, 20, 19):
            reply = backend.rpc('bridge.autostore_bag_item', {
                'sourceBag': 255,
                'sourceSlot': int(slot),
                'destinationBag': int(dst_bag),
            })
            row['destination_bag'] = dst_bag
            row['reply'] = reply
            if isinstance(reply, dict) and 'error' in reply:
                continue
            dl = time.monotonic() + 4.0
            while time.monotonic() < dl:
                st = safe(backend, char_guid)
                if all_equipped_slots(st, char_guid).get(slot) == '0':
                    row['confirmed'] = True
                    unequipped = True
                    save_fn()
                    break
                time.sleep(0.15)
            if unequipped:
                break
        if not unequipped:
            raise RuntimeError(f'failed to unequip slot={slot} guid={iguid} entry={entry}')


def destroy_remaining_non_kept(backend, char_guid, report, save_fn):
    """Destroy all remaining non-kept carried items via verified CMSG_DESTROYITEM (0x111)."""
    state = safe(backend, char_guid)
    slots, _ = carried_item_slots(state, char_guid)
    by_g = {str(o.get('guid')): o for o in state.get('visible_objects', [])}
    items = []
    for bag, slot, iguid in slots:
        obj = by_g.get(str(iguid))
        if obj and int(obj.get('entry') or 0) > 0:
            items.append((int(bag), int(slot), str(iguid), int(obj['entry']), max(1, int(obj.get('stack_count') or 1))))
    meta = query_item_templates([e for _, _, _, e, _ in items]) if items else {}

    for bag, slot, iguid, entry, count in items:
        info = meta.get(entry) or {}
        if is_kept_item(entry, info):
            continue
        if bag == 255 and 19 <= slot <= 22:
            raise RuntimeError(f'refusing to destroy equipped bag slot {slot}')
        row = {
            'entry': entry,
            'name': info.get('name', str(entry)),
            'guid': iguid,
            'bag': bag,
            'slot': slot,
            'count': count,
            'opcode': '0x111',
            'dispatched': True,
        }
        report['destroys'].append(row)
        save_fn()
        reply = backend.rpc('bridge.destroy_item', {'bag': bag, 'slot': slot, 'count': 0})
        row['reply'] = reply
        if isinstance(reply, dict) and 'error' in reply:
            raise RuntimeError(f'destroy_item rejected for {entry} ({bag},{slot}): {reply}')
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl:
            st = safe(backend, char_guid)
            cur_guids = {str(r[2]) for r in carried_item_slots(st, char_guid)[0]}
            if iguid not in cur_guids:
                row['confirmed'] = True
                save_fn()
                break
            time.sleep(0.15)
        else:
            raise RuntimeError(f'destroy_item unconfirmed for {entry} guid={iguid} ({bag},{slot})')


def _preflight(char_guid):
    win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
    db_gate = r'C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py'
    db = json.loads(subprocess.check_output([win_py, '-B', db_gate, '--char-guid', str(char_guid)], text=True, timeout=15))
    ps = subprocess.check_output(['ps', '-eo', 'args'], text=True)
    if (
        db['online']
        or (int(db.get('flags') or 0) & ~0x20) != 0
        or db['health'] <= 0
        or 'agent-wow-cli' in ps
        or 'leveling_rectangle.py _worker' in ps
    ):
        raise SystemExit(f'unsafe preflight: db={db}')
    return db


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run-id', required=True)
    ap.add_argument('--char-guid', default='14')
    ap.add_argument('--bridge-dir', default='/home/wowlab/wow-research/bridge-151077')
    ap.add_argument('--corridor', type=Path, default=ROOT / '.cache/ora_farwatch_to_taurajo_corridor.json')
    args = ap.parse_args()

    char_guid = str(args.char_guid)
    if char_guid in ('8', '9', '10'):
        raise SystemExit(f'Refusing to touch protected character guid={char_guid}')

    report_path = ROOT / f'results/pure_network/taurajo_strip_{args.run_id}.json'
    if report_path.exists():
        raise SystemExit(f'report exists: {report_path}')

    db_before = _preflight(char_guid)
    corridor_data = json.loads(args.corridor.read_text(encoding='utf-8'))
    legs = corridor_data['legs']
    hostile_entries = build_hostile_entry_table()

    lock_file = None
    if fcntl is not None:
        lock_path = ROOT / f'.cache/leveling_chain_guid{char_guid}.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open('a+')
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    os.environ['AGENT_WOW_BRIDGE_DIR'] = str(args.bridge_dir)
    os.environ.setdefault('AGENT_WOW_CLI', '/home/wowlab/wow-research/agent-wow-cli-local18')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ID', '1')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ADDRESS', '127.0.0.1:8085')
    os.environ.setdefault('AGENT_WOW_MMAPS', '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')
    configure_session_env()

    backend = PureNetworkBackend(args.run_id, self_guid=char_guid)
    report = {
        'run_id': args.run_id,
        'char_guid': char_guid,
        'status': 'started',
        'started_at': time.time(),
        'db_before': db_before,
        'legs': [],
        'patrol_holds': [],
        'unequips': [],
        'sales': [],
        'destroys': [],
    }

    def save(*_):
        tmp = report_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
        tmp.replace(report_path)

    try:
        backend.open()
        st = safe(backend, char_guid)
        here = _current_pos3(backend, st)
        player_level = int((st.get('self') or {}).get('level') or db_before.get('level') or 10)
        report['money_before'] = read_coinage(st, char_guid)
        save()

        # Determine which leg to start from (supports clean resume if already partway)
        walk_order = ['fw_to_kurall', 'kurall_to_xr', 'xr_to_taurajo_gate', 'taurajo_gate_to_vendor']
        vendor_pt = legs['taurajo_gate_to_vendor'][-1]
        if math.dist(here, vendor_pt) > 5.0:
            best_leg_idx = 0
            best_d = float('inf')
            for i, name in enumerate(walk_order):
                d = min(math.dist(here, p[:3]) for p in legs[name])
                if d < best_d:
                    best_d = d
                    best_leg_idx = i
            if best_d > 10.0:
                raise RuntimeError(f'start pos {here} is {best_d:.2f} yd from all legs')
            for name in walk_order[best_leg_idx:]:
                res = walk_leg_guarded(
                    backend,
                    char_guid,
                    legs[name],
                    phase=name,
                    hostile_entries=hostile_entries,
                    player_level=player_level,
                    report=report,
                    save_fn=save,
                )
                report['legs'].append(res)
                save()

        # At Sanuye Runetotem (10380) in Camp Taurajo!
        vguid = open_vendor(backend, char_guid, TAURAJO_VENDOR_ENTRY)
        report['vendor_guid'] = vguid
        save()

        # Phase 1: Sell carried bag items first (frees backpack slots for unequipping 0..18)
        sell_carried_non_kept(backend, char_guid, vguid, report, save)

        # Phase 2: Unequip ALL equipment slots 0..18 via CMSG_AUTOSTORE_BAG_ITEM (0x10B)
        unequip_all_gear(backend, char_guid, report, save)

        # Phase 3: Sell all newly-unequipped equipment items
        sell_carried_non_kept(backend, char_guid, vguid, report, save)

        # Phase 4: Destroy all remaining unsellable non-kept items via CMSG_DESTROYITEM (0x111)
        destroy_remaining_non_kept(backend, char_guid, report, save)

        # Phase 5: Walk 21.5 yd to Camp Taurajo Mailbox (153578)
        mb_res = walk_leg_guarded(
            backend,
            char_guid,
            legs['vendor_to_mailbox'],
            phase='vendor_to_mailbox',
            hostile_entries=hostile_entries,
            player_level=player_level,
            report=report,
            save_fn=save,
        )
        report['legs'].append(mb_res)

        st_end = safe(backend, char_guid)
        eq_end = all_equipped_slots(st_end, char_guid)
        slots_end, total_slots = carried_item_slots(st_end, char_guid)
        by_g = {str(o.get('guid')): o for o in st_end.get('visible_objects', [])}
        rem = []
        for bag, slot, iguid in slots_end:
            obj = by_g.get(str(iguid)) or {}
            rem.append({
                'bag': bag,
                'slot': slot,
                'guid': str(iguid),
                'entry': int(obj.get('entry') or 0),
                'count': int(obj.get('stack_count') or 1),
            })
        report['after_equipped_0_18'] = {str(s): eq_end.get(s, '0') for s in range(19)}
        report['after_bags_19_22'] = {str(s): eq_end.get(s, '0') for s in range(19, 23)}
        report['after_carried'] = rem
        report['after_total_slots'] = total_slots
        report['money_after'] = read_coinage(st_end, char_guid)
        report['final_pos'] = _current_pos3(backend, st_end)
        report['status'] = 'taurajo_strip_clear_verified'
        save()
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
        'sold_count': sum(1 for r in report['sales'] if r.get('confirmed')),
        'unequipped_count': sum(1 for r in report['unequips'] if r.get('confirmed')),
        'destroyed_count': sum(1 for r in report['destroys'] if r.get('confirmed')),
        'money_before': report.get('money_before'),
        'money_after': report.get('money_after'),
        'final_pos': report.get('final_pos'),
        'elapsed_s': round(report['finished_at'] - report['started_at'], 1),
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
