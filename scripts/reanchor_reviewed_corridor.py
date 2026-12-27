"""Return an offline living character from a unique point on a reviewed return corridor."""
import argparse
import fcntl
import json
import math
import os
from pathlib import Path
import time

from agent_wow_attackers import active_attackers
from agent_wow_exit_recovery import finish_session
from agent_wow_field_guard import assess
from agent_wow_session import PureNetworkBackend
from agent_wow_surface_plan import hostile_entries_from_rows, load_world_rows
from agent_wow_town_service import _is_safe_idle, _walk_town_path
from corpse_recovery_run import configure_session_env
from leveling_chain import query_live_db, list_active_game_processes, WORKER_LOCK_PATH


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('plan', type=Path)
    p.add_argument('run_id')
    p.add_argument('--char-guid', default='9')
    args = p.parse_args()
    if not args.run_id.isidentifier():
        p.error('run id must be an identifier')
    spec = json.loads(args.plan.read_text(encoding='utf-8'))
    route = spec['base']['back']
    anchor = spec['base']['login_anchor']
    result = Path('results/pure_network') / f'reanchor_{args.run_id}.json'
    lock = WORKER_LOCK_PATH.open('a+')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = query_live_db(args.char_guid)
    if result.exists() or db['online'] or db['flags'] & ~0x20 or db['health'] <= 0 or list_active_game_processes():
        p.error('existing report or unsafe ownership/character state')
    origin = db['position']
    candidates = [('base.back', route, False)]
    tail = spec.get('guard_retreat_tail') or {}
    if isinstance(tail, dict) and tail.get('from_refuge'):
        candidates.append(('guard_retreat_tail.from_refuge', tail['from_refuge'], True))
    corridor_source = None
    corridor_route = None
    matches = []
    for source_name, cand_route, allow_z_snap in candidates:
        if math.dist(cand_route[-1], anchor) > .10:
            continue
        if allow_z_snap:
            m = [
                i for i, point in enumerate(cand_route)
                if math.hypot(point[0] - origin[0], point[1] - origin[1]) < .15
                and abs(point[2] - origin[2]) <= 1.5
            ]
        else:
            m = [i for i, point in enumerate(cand_route) if math.dist(point, origin) < .10]
        if len(m) == 1:
            corridor_source = source_name
            corridor_route = cand_route
            matches = m
            break
    if len(matches) != 1 or db['map'] != spec.get('map', 1):
        p.error('persisted location is not uniquely on the reviewed corridor')
    path = [origin, *corridor_route[matches[0] + 1:]]
    hostile = hostile_entries_from_rows(load_world_rows(spec.get('world_rows_file')))
    os.environ.setdefault('AGENT_WOW_CLI', '/home/wowlab/wow-research/agent-wow-cli-local18')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ID', '1')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ADDRESS', '127.0.0.1:8085')
    os.environ.setdefault('AGENT_WOW_MMAPS', '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')
    configure_session_env()
    backend = PureNetworkBackend(args.run_id, self_guid=args.char_guid)
    report = {'db_before': db, 'moves': [], 'anchor': anchor, 'corridor_source': corridor_source, 'corridor_index': matches[0]}

    def save(*_):
        temp = result.with_suffix('.json.tmp')
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(result)

    def clear(state, here, chunk):
        attackers = {x['guid'] for x in active_attackers(state, args.char_guid)}
        return not any(x['blocked'] for x in assess(state, here, chunk, None, hostile, backend.stream_now(), attackers))

    try:
        save()
        backend.open()
        if math.dist(backend.submitted_position[:3], origin) > .10 or not _is_safe_idle(backend.drain(), args.char_guid):
            raise RuntimeError('unsafe live origin')
        ok, _, reason = _walk_town_path(backend, path, anchor, self_guid=args.char_guid, phase='reanchor',
                                        assess_path_fn=clear, record_move_fn=report['moves'].append, run_id=args.run_id)
        if not ok:
            raise RuntimeError(f'return stopped: {reason}')
        until = time.monotonic() + 65
        while time.monotonic() < until:
            state = backend.drain()
            if not _is_safe_idle(state, args.char_guid) or state['self']['health'] != state['self']['max_health']:
                raise RuntimeError('return anchor did not remain safe')
            time.sleep(1)
        report['safe65'] = True
    except Exception as exc:
        report['error'] = repr(exc)
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=0, checkpoint=save)
        report['db_after'] = query_live_db(args.char_guid)
        save()
        lock.close()
    ok = report.get('safe65') and not report['db_after']['online'] and math.dist(report['db_after']['position'], anchor) < .10
    print(json.dumps({'safe65': report.get('safe65'), 'error': report.get('error'), 'db_after': report['db_after']}))
    raise SystemExit(0 if ok else 1)


if __name__ == '__main__':
    main()
