"""Learn explicitly selected or all available affordable warrior abilities at a normal trainer.

Reusable across characters and verified Detour corridors (`--corridor-plan`).
Honors prebuilt AGENT_WOW_BRIDGE_DIR, exclusive owner lock, independent DB preflight,
and optional anchor return + safe65 logout verification.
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

import agent_wow_session as session
from agent_wow_attackers import active_attackers, directed_attacker_ids
from agent_wow_exit_recovery import finish_session
from agent_wow_session import PureNetworkBackend
from agent_wow_town_service import read_coinage
from agent_wow_travel import travel
from corpse_recovery_run import configure_session_env, follow_detour_corridor


def trainer_list(raw):
    if len(raw) < 17:
        raise ValueError('truncated trainer header')
    guid, kind, count = struct.unpack_from('<QII', raw)
    if count > 1000 or len(raw) < 16 + count * 38 + 1:
        raise ValueError('truncated/oversize trainer list')
    rows = []
    for index in range(count):
        values = struct.unpack_from('<IBIIIBIIIII', raw, 16 + index * 38)
        rows.append({
            'spell': values[0],
            'usable': values[1],
            'cost': values[2],
            'required_level': values[5],
            'required_skill': values[6],
            'required_skill_rank': values[7],
            'required_spells': list(values[8:]),
        })
    if raw[-1:] != b'\0':
        raise ValueError('unterminated trainer greeting')
    return {'guid': str(guid), 'type': kind, 'spells': rows}


def select_next_trainable(listing, *, money_copper, reserve=50, exclude_spells=(), max_level=None):
    """Pick the next lowest-level affordable trainable (usable==0) spell from SMSG_TRAINER_LIST."""
    excluded = {int(s) for s in exclude_spells}
    candidates = []
    for row in (listing or {}).get('spells') or ():
        if row.get('usable') != 0:
            continue
        spell = int(row['spell'])
        if spell in excluded:
            continue
        req_lv = int(row.get('required_level') or 0)
        if max_level is not None and req_lv > int(max_level):
            continue
        cost = int(row.get('cost') or 0)
        if int(money_copper) - cost < int(reserve):
            continue
        candidates.append((req_lv, spell, row))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def events(backend, opcode, baseline):
    return [
        e for e in backend.drain()['event_log']
        if e.get('opcode') == opcode and e['sequence'] > baseline
    ]


def request_list(backend, guid):
    baseline = backend.cursor
    reply = backend.rpc('bridge.trainer_list', {'guid': guid})
    if 'error' in reply:
        raise RuntimeError(f'trainer list RPC rejected: {reply}')
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        for event in events(backend, 0x1b1, baseline):
            result = trainer_list(base64.b64decode(event['payload_base64']))
            if result['guid'] == guid:
                return result
        time.sleep(0.2)
    raise RuntimeError('trainer list not confirmed')


def safe(backend, self_guid='9'):
    state = backend.drain()
    me = state['self']
    if me.get('in_combat') is not False or me.get('ghost') or (me.get('health') or 0) <= 0:
        raise RuntimeError('unsafe training state')
    if directed_attacker_ids(state, self_guid) or active_attackers(state, self_guid):
        raise RuntimeError('active attackers during training')
    return state


def wait_out_of_combat(backend, self_guid='9', timeout=30.0):
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        state = backend.drain()
        me = state['self']
        if me.get('ghost') or (me.get('health') or 0) <= 0:
            raise RuntimeError('character died waiting to clear combat')
        if (me.get('in_combat') is False
                and not directed_attacker_ids(state, self_guid)
                and not active_attackers(state, self_guid)):
            return state
        time.sleep(0.4)
    raise RuntimeError('combat did not clear before timeout')


def buy_spell_verified(backend, guid, row, *, self_guid='9', report, save):
    """Dispatch CMSG_TRAINER_BUY_SPELL once and verify 0x1B3 + known + exact copper delta."""
    spell = int(row['spell'])
    cost = int(row['cost'])
    before = read_coinage(safe(backend, self_guid), self_guid)
    if before is None:
        raise RuntimeError('coinage unknown before trainer buy')
    purchase = {
        'spell': spell,
        'required_level': int(row.get('required_level') or 0),
        'listed_cost': cost,
        'money_before': before,
        'dispatched': True,
    }
    report['purchases'].append(purchase)
    baseline = backend.cursor
    save()
    purchase['reply'] = backend.rpc('bridge.trainer_buy', {'guid': guid, 'spell': spell})
    if 'error' in purchase['reply']:
        raise RuntimeError(f'trainer buy RPC rejected for {spell}; no retry')

    deadline = time.monotonic() + 8.0
    success = False
    while time.monotonic() < deadline:
        for event in events(backend, 0x1b3, baseline):
            data = base64.b64decode(event['payload_base64'])
            if len(data) == 12 and struct.unpack('<QI', data) == (int(guid), spell):
                success = True
        if success:
            break
        time.sleep(0.15)

    after_list = request_list(backend, guid)
    known = next((r for r in after_list['spells'] if r['spell'] == spell), {})
    after_money = read_coinage(safe(backend, self_guid), self_guid)
    if cost > 0 and after_money == before:
        settle_deadline = time.monotonic() + 2.5
        while time.monotonic() < settle_deadline:
            time.sleep(0.15)
            after_money = read_coinage(safe(backend, self_guid), self_guid)
            if after_money != before:
                break
    purchase.update(
        success_packet=success,
        known_after=known.get('usable') == 2,
        money_after=after_money,
        actual_cost=(before - after_money) if after_money is not None else None,
    )
    purchase['confirmed'] = (
        success
        and purchase['known_after']
        and after_money is not None
        and (before - after_money) == cost
    )
    save()
    if not purchase['confirmed']:
        raise RuntimeError(f'purchase unconfirmed for spell {spell}; inspect without repeat')
    return after_list


def _preflight_db_and_ps(char_guid, expected_anchor=None):
    win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
    db_gate = r'C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py'
    db = json.loads(subprocess.check_output(
        [win_py, '-B', db_gate, '--char-guid', str(char_guid)], text=True, timeout=15
    ))
    ps = subprocess.check_output(['ps', '-eo', 'args'], text=True)
    if (db['online'] or (int(db.get('flags') or 0) & ~32) != 0 or db['health'] <= 0
            or 'agent-wow-cli' in ps or 'netprobe_idle.py _hold' in ps
            or 'leveling_rectangle.py _worker' in ps):
        raise SystemExit(f'unsafe preflight for training: db={db}')
    if expected_anchor is not None and math.dist(db['position'][:3], expected_anchor[:3]) > 0.25:
        raise SystemExit(
            f"character not at expected login anchor {expected_anchor[:3]}: db_pos={db['position']}"
        )
    return db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--char-guid', default='9')
    parser.add_argument('--trainer-entry', type=int, default=3153)
    parser.add_argument('--goal', nargs=3, type=float, default=[-639.344, -4230.19, 38.5605])
    parser.add_argument('--corridor-plan', type=Path, default=None,
                        help='Optional versioned stage JSON whose base.out/base.back lead to/from the trainer')
    parser.add_argument('--return-to-anchor', action='store_true',
                        help='Walk base.back to login_anchor after training (requires --corridor-plan)')
    parser.add_argument('--safe65', action='store_true',
                        help='Verify 65s full-HP out-of-combat settlement at login_anchor before logout')
    parser.add_argument('--learn', nargs='*', type=int, default=[])
    parser.add_argument('--learn-all-available', action='store_true',
                        help='Iteratively buy all affordable usable==0 trainer spells (unlocking rank chains)')
    parser.add_argument('--max-purchases', type=int, default=60)
    parser.add_argument('--reserve', type=int, default=50)
    args = parser.parse_args()

    if args.return_to_anchor and args.corridor_plan is None:
        parser.error('--return-to-anchor requires --corridor-plan')

    path = ROOT / f'results/pure_network/training_{args.run_id}.json'
    if path.exists():
        raise SystemExit('training report exists')

    corridor_spec = None
    expected_anchor = None
    if args.corridor_plan is not None:
        plan_path = args.corridor_plan if args.corridor_plan.is_file() else (ROOT / args.corridor_plan)
        corridor_spec = json.loads(plan_path.read_text(encoding='utf-8'))
        expected_anchor = (corridor_spec.get('base') or {}).get('login_anchor') or corridor_spec.get('login_anchor')

    db_before = _preflight_db_and_ps(args.char_guid, expected_anchor=expected_anchor)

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
        'trainer_entry': args.trainer_entry,
        'status': 'unknown',
        'started_at': time.time(),
        'db_before': db_before,
        'purchases': [],
    }

    def save(_=None):
        temp = path.with_suffix('.json.tmp')
        temp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        temp.replace(path)

    try:
        backend.open()
        state = safe(backend, char_guid)
        report['money_before'] = read_coinage(state, char_guid)
        report['travel'] = {}
        if corridor_spec is not None:
            out_path = corridor_spec['base']['out']
            out_moves, landed = follow_detour_corridor(
                backend, out_path, phase='trainer_outbound', require_alive=True, save_fn=save
            )
            report['travel'] = {
                'mode': 'corridor_plan',
                'plan': str(args.corridor_plan),
                'outbound_chunks': len(out_moves),
                'landed': landed,
                'goal_gap': round(math.dist(landed, out_path[-1][:3]), 4),
            }
            state = wait_out_of_combat(backend, char_guid, timeout=30.0)
        else:
            travel(backend, report=report['travel'], goal=args.goal, legs=20, radius=20, stop_distance=3)
            state = safe(backend, char_guid)

        here = list((backend.submitted_position or backend.observed_position)[:3])
        trainers = []
        find_deadline = time.monotonic() + 8.0
        while time.monotonic() < find_deadline:
            trainers = [
                o for o in state['visible_objects']
                if o.get('entry') == args.trainer_entry
                and (o.get('movement') or {}).get('position_xyzo')
                and math.dist(here, o['movement']['position_xyzo'][:3]) <= 5.5
            ]
            if trainers:
                break
            time.sleep(0.3)
            state = safe(backend, char_guid)
        if len(trainers) != 1:
            raise RuntimeError(f'trainer {args.trainer_entry} not uniquely in range (found={len(trainers)})')
        guid = trainers[0]['guid']
        report['trainer'] = {
            'guid': guid,
            'entry': args.trainer_entry,
            'position': here,
            'trainer_position': trainers[0]['movement']['position_xyzo'][:3],
            'distance': round(math.dist(here, trainers[0]['movement']['position_xyzo'][:3]), 3),
        }
        listing = request_list(backend, guid)
        report['list_before'] = listing
        save()

        attempted = set()
        if args.learn_all_available:
            while len(report['purchases']) < int(args.max_purchases):
                cur_money = read_coinage(safe(backend, char_guid), char_guid)
                if cur_money is None:
                    raise RuntimeError('coinage unknown during training loop')
                nxt = select_next_trainable(
                    listing,
                    money_copper=cur_money,
                    reserve=args.reserve,
                    exclude_spells=attempted,
                )
                if nxt is None:
                    break
                attempted.add(int(nxt['spell']))
                listing = buy_spell_verified(
                    backend, guid, nxt, self_guid=char_guid, report=report, save=save
                )
        else:
            for spell in args.learn:
                listing = request_list(backend, guid)
                row = next((r for r in listing['spells'] if r['spell'] == spell), None)
                if row is None or row['usable'] not in (0, 2):
                    raise RuntimeError(f'spell {spell} not available')
                if row['usable'] == 2:
                    report.setdefault('already_known', []).append(spell)
                    continue
                before = read_coinage(safe(backend, char_guid), char_guid)
                if before is None or before - row['cost'] < args.reserve:
                    report.setdefault('unaffordable', []).append(row)
                    continue
                listing = buy_spell_verified(
                    backend, guid, row, self_guid=char_guid, report=report, save=save
                )

        report['list_after'] = request_list(backend, guid)
        report['money_after'] = read_coinage(safe(backend, char_guid), char_guid)
        report['total_spent_copper'] = (
            (report['money_before'] - report['money_after'])
            if report['money_before'] is not None and report['money_after'] is not None
            else None
        )
        save()

        if args.return_to_anchor and corridor_spec is not None:
            back_path = corridor_spec['base']['back']
            back_moves, back_landed = follow_detour_corridor(
                backend, back_path, phase='trainer_return', require_alive=True, save_fn=save
            )
            anchor_gap = round(math.dist(back_landed, expected_anchor[:3]), 4)
            report['return_travel'] = {
                'chunks': len(back_moves),
                'landed': back_landed,
                'anchor_gap': anchor_gap,
            }
            if anchor_gap > 0.2:
                raise RuntimeError(f'return travel did not land on login_anchor: gap={anchor_gap}')
            wait_out_of_combat(backend, char_guid, timeout=30.0)
            if args.safe65:
                heal_until = time.monotonic() + 60.0
                while time.monotonic() < heal_until:
                    me = backend.drain()['self']
                    if me['health'] >= me['max_health'] and me['in_combat'] is False and not me['ghost']:
                        break
                    time.sleep(1.0)
                safe_until = time.monotonic() + 65.0
                while time.monotonic() < safe_until:
                    st_s = backend.drain()
                    me = st_s['self']
                    if (me['health'] != me['max_health'] or me['ghost']
                            or me['in_combat'] is not False
                            or active_attackers(st_s, char_guid)):
                        raise RuntimeError(f'safe65 broken after return: {me}')
                    time.sleep(2.0)
                report['safe65'] = True

        report['status'] = 'training_verified'
    except Exception as exc:
        report['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=0, checkpoint=save)
        report['finished_at'] = time.time()
        save()
        if lock_file is not None:
            lock_file.close()

    print(json.dumps({
        'run_id': report.get('run_id'),
        'status': report.get('status'),
        'error': report.get('error'),
        'purchases_count': len(report.get('purchases') or []),
        'purchased_spells': [p['spell'] for p in (report.get('purchases') or []) if p.get('confirmed')],
        'money_before': report.get('money_before'),
        'money_after': report.get('money_after'),
        'total_spent_copper': report.get('total_spent_copper'),
        'return_travel': report.get('return_travel'),
        'safe65': report.get('safe65'),
    }, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report.get('status') == 'training_verified' and not report.get('error') else 1)


if __name__ == '__main__':
    main()
