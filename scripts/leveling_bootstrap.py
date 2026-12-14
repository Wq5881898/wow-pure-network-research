"""Plan Orc warrior levels 1–18; optionally supervise one bounded candidate run."""
import argparse
import json
import math
import os
import re
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile

from agent_wow_stage_identity import stage_identity_blockers
from leveling_chain import chain_lock_path, inspect_status, is_flock_held, preflight_stage, query_live_db


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'data/quest_routes/orc_warrior_bootstrap.json'


def query_quests(guid, ids):
    """Read saved progress on Windows, where the local MySQL CLI is installed."""
    guid, ids = int(guid), [int(q) for q in ids]
    if os.name != 'nt':
        win_python = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
        code = ('import json,sys;sys.path.insert(0,"scripts");from leveling_bootstrap import query_quests;'
                f'print(json.dumps(query_quests({guid}, {ids!r})))')
        result = subprocess.check_output([win_python, '-B', '-c', code], cwd=ROOT, text=True, timeout=20)
        return {int(k): v for k, v in json.loads(result).items()}
    from leveling_run import MYSQL, database_settings

    wanted = ','.join(map(str, ids))
    host, port, user, password, database = database_settings()
    sql = (f'SELECT quest, status, mobcount1, itemcount1 FROM character_queststatus '
           f'WHERE guid={guid} AND quest IN ({wanted});'
           f'SELECT quest, -1, 0, 0 FROM character_queststatus_rewarded '
           f'WHERE guid={guid} AND quest IN ({wanted});')
    result = subprocess.run([MYSQL, '-h', host, '-P', port, '-u', user, '-N', '-B', database,
                             '-e', sql], env={**os.environ, 'MYSQL_PWD': password},
                            capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError('saved quest status unavailable')
    states = {}
    for line in result.stdout.splitlines():
        quest, status, kills, items = map(int, line.split('\t'))
        states[quest] = {'status': status, 'kills': kills, 'items': items}
    return states


def quest_checkpoint(quest, level, saved):
    record = (saved or {}).get(quest['quest'], {})
    status = record.get('status')
    if saved is None:
        action = 'saved_status_unavailable'
    elif status in (-1, 1):
        action = {-1: 'done', 1: 'verify_turn_in_live'}[status]
    elif status not in (None, 0, 3):
        action = 'reconcile_saved_status'
    elif level < quest.get('recommended_level', quest['min_level']):
        action = 'wait_for_level' if level < quest['min_level'] else 'review_before_objective'
    elif status == 3:
        action = 'resume_objective'
    elif ('requires_rewarded' in quest and
          saved.get(quest['requires_rewarded'], {}).get('status') != -1):
        action = 'wait_for_prerequisite'
    else:
        action = 'verify_giver_menu_live'
    return {**quest, 'saved': record or None, 'next_action': action}


def snapshot_ready(db):
    def number(key):
        value = db.get(key)
        return type(value) in (int, float) and math.isfinite(value)

    position = db.get('position')
    return (all(type(db.get(k)) is int for k in ('level', 'xp', 'online', 'flags', 'map', 'race', 'class_id'))
            and re.fullmatch(r'[1-9][0-9]*', str(db.get('char_guid'))) is not None
            and number('health') and number('durability_ratio')
            and isinstance(position, (list, tuple)) and len(position) == 3
            and all(type(coord) in (int, float) and math.isfinite(coord) for coord in position))


def plan_route(manifest, db, *, saved=None, char_guid=None):
    level = db.get('level')
    guid = str(db.get('char_guid'))
    blockers = stage_identity_blockers({'character_profile': manifest['profile']}, db)
    if char_guid is not None and guid != str(char_guid):
        blockers.append('snapshot_guid_mismatch')
    if guid == '9':
        blockers.append('netprobe_reference_character')
    if db.get('online') != 0:
        blockers.append('character_not_confirmed_offline')
    valid = snapshot_ready(db)
    if not valid:
        blockers.append('character_snapshot_incomplete')
    elif db['flags'] & ~32 or db['health'] <= 0:
        blockers.append('character_not_ready')
    if db.get('map') != 1:
        blockers.append('bootstrap_requires_kalimdor')
    band = next((b for b in manifest['bands'] if b['from'] <= level < b['to']), None) if type(level) is int else None
    result = {'character': db, 'band': band, 'blockers': blockers, 'short_window': None}
    if band is None:
        blockers.append('outside_bootstrap_levels_1_to_18')
        return result
    result['quests'] = [quest_checkpoint(q, level, saved) for q in manifest['starter_quests']
                        if q['quest'] in band.get('quests', ())]
    if band['status'] != 'smoke_candidate':
        blockers.append(band['status'])
        return result
    rel = f"data/stages/{band['stage']}.json"
    if not (ROOT / rel).is_file():
        blockers.append(f'candidate_stage_missing:{rel}')
        return result
    spec = json.loads((ROOT / rel).read_text(encoding='utf-8'))
    anchor = spec['base']['login_anchor']
    result.update(stage=rel, login_anchor=anchor)
    if not valid:
        return result
    dist = math.dist(db['position'], anchor)
    result['anchor_distance'] = round(dist, 3)
    if dist > .1:
        blockers.append('reviewed_anchor_required')
    if db.get('health', 0) < spec['min_start_health']:
        blockers.append('below_stage_health_minimum')
    if db.get('durability_ratio', 0) < spec['min_durability_ratio']:
        blockers.append('below_stage_durability_minimum')
    if spec.get('spawn_memory_file') and not (ROOT / spec['spawn_memory_file']).is_file():
        blockers.append('shared_seed_memory_missing')
    return result


def smoke_window(result, preflight, owner, *, chain_locked=False):
    """Expose only one bounded window after a second, independent readiness check."""
    if result['blockers']:
        return None
    result['preflight'] = preflight
    result['blockers'].extend(preflight.get('blockers', ()))
    if not preflight.get('ready'):
        if not result['blockers']:
            result['blockers'].append('stage_preflight_not_ready')
        return None
    db = result['character']
    latest = preflight.get('db') or {}
    if not snapshot_ready(latest) or latest['online'] != 0:
        result['blockers'].append('second_snapshot_not_confirmed_offline')
    elif any(latest[k] != db[k] for k in ('char_guid', 'level', 'xp', 'race', 'class_id', 'map')):
        result['blockers'].append('snapshot_identity_or_progress_changed')
    if chain_locked or any(owner.get(k) for k in ('supervisor_alive', 'worker_alive', 'stop_after_segment_armed')):
        result['blockers'].append('active_or_armed_chain')
    if result['blockers']:
        return None
    sid = result['band']['stage']
    mem = (f".cache/bootstrap_guid{db['char_guid']}_{sid}_spawns.json"
           if sid in (
               '01_05_durotar_valley_of_trials',
               '05_09_durotar_razorhill_south',
               '09_12_durotar_farwatch_east',
               '13_15_barrens_kurall_north',
               '15_18_barrens_kurall_south',
               '18_19_barrens_ne',
           ) else None)
    return {'field_seconds': 600, 'max_kills': 15, 'anchor': result['login_anchor'], 'spawn_memory': mem,
            'next': '验证角色主手、技能、包及返锚条件后，才开始一个有限实机窗口'}


def smoke_command(result, run_id):
    window = result['short_window']
    if not window or result['blockers']:
        raise ValueError('candidate window is blocked')
    db = result['character']
    cmd = [sys.executable, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
           str(ROOT / result['stage']), '--char-guid', str(db['char_guid']),
           '--start-level', str(db['level']), '--stop-level', str(result['band']['to']),
           '--run-prefix', run_id, '--field-seconds', str(window['field_seconds']),
           '--max-kills', str(window['max_kills']), '--max-segments', '1',
           '--max-auto-corpse-recoveries', '0', '--no-bounds-expansion']
    if window['spawn_memory']:
        cmd += ['--spawn-memory-file', str(ROOT / window['spawn_memory'])]
    return cmd


def ensure_spawn_seed(source, target):
    """Publish only geometry; do not inherit another character's sightings or kills."""
    if target.exists():
        return
    shared = json.loads(source.read_text(encoding='utf-8'))
    keys = ('bounds', 'min_patrol_spots', 'cluster_radius', 'spot_radius',
            'attack_radius', 'respawn_estimate_seconds', 'sweep_ids')
    seed = {k: shared[k] for k in keys if k in shared}
    spot_keys = ('id', 'pos', 'nav_pos', 'entries', 'levels')
    seed['spots'] = [{k: s[k] for k in spot_keys if k in s} for s in shared['spots']]
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=target.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            json.dump(seed, handle)
            handle.close()
            # Publish atomically without replacing a per-GUID file from another invocation.
            os.link(tmp, target)
        except FileExistsError:
            pass
        finally:
            tmp.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--char-guid', type=int, required=True)
    parser.add_argument('--smoke-run-id', help='Explicitly launch one candidate window from WoWLab WSL after loadout review')
    args = parser.parse_args()
    if args.char_guid < 1:
        parser.error('expected a positive character GUID')
    if args.smoke_run_id is not None and (os.name == 'nt' or
                                         not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_]{0,39}', args.smoke_run_id)):
        parser.error('smoke launch requires WoWLab WSL and a run ID of 1–40 alphanumeric/underscore characters')
    manifest = json.loads(MANIFEST.read_text(encoding='utf-8'))
    try:
        db = query_live_db(args.char_guid)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
        print(json.dumps({'char_guid': str(args.char_guid), 'blockers': ['character_snapshot_unavailable'],
                          'short_window': None}, ensure_ascii=False, indent=2))
        raise SystemExit(1)
    ids = [q['quest'] for q in manifest['starter_quests']]
    saved = None
    if snapshot_ready(db) and db['online'] == 0 and 1 <= db['level'] < 12:
        try:
            saved = query_quests(args.char_guid, ids)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            pass  # Unknown is not the same as an empty quest log.
    result = plan_route(manifest, db, saved=saved, char_guid=args.char_guid)
    if not result['blockers']:
        # Query again through the normal preflight, including the existing worker/DB gates.
        pre = preflight_stage(ROOT / result['stage'], char_guid=str(args.char_guid))
        result['short_window'] = smoke_window(result, pre, inspect_status(str(args.char_guid)),
                                             chain_locked=is_flock_held(chain_lock_path(args.char_guid)))
    if args.smoke_run_id:
        window = result['short_window']
        if window is None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            raise SystemExit(1)
        run_id = f'bootstrap_g{args.char_guid}_{args.smoke_run_id}'
        if any((ROOT / 'results/pure_network').glob(f'*{run_id}*')):
            parser.error('run ID already has artifacts; use a new ID and review the previous result')
        mem = window['spawn_memory']
        if mem:
            stage = json.loads((ROOT / result['stage']).read_text(encoding='utf-8'))
            ensure_spawn_seed(ROOT / stage['spawn_memory_file'], ROOT / mem)
        # Replace this wrapper so the normal supervisor retains its signal and owner semantics.
        os.chdir(ROOT)
        os.execv(sys.executable, smoke_command(result, run_id))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
