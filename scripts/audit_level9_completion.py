"""Offline final leveling evidence and independent read-only DB verification."""
import hashlib
import json
import os
import subprocess
from pathlib import Path
from agent_wow_worldstate import IncrementalWorld
from check_route_safety import MYSQL, CONFIG

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / 'results/pure_network'


def audit(run):
    path = FOLDER / f'agent_wow_bridge_{run}.packets.json'
    capture = json.loads(path.read_bytes())
    report = json.loads((FOLDER / f'efficiency_{run}.json').read_bytes())
    world = IncrementalWorld(capture['session_id'], capture['self_guid'])
    world.max_packets = 100000
    minimum = None
    level9 = None
    starts_after = []
    for packet in capture['packets']:
        state = world.apply([packet])
        me = state.get('self') or {}
        hp = me.get('health')
        if hp is not None and (minimum is None or hp < minimum['health']):
            minimum = {'health': hp, 'sequence': packet['sequence']}
        if me.get('level', 0) >= 9 and level9 is None:
            level9 = packet['sequence']
        if level9 is not None:
            starts_after.extend(e['sequence'] for e in state['event_log']
                                if e.get('sequence') == packet['sequence']
                                and e.get('kind') == 'attack_start'
                                and (e.get('attack') or {}).get('attacker_guid') == '9')
    return {'run': run, 'packet_count': len(capture['packets']),
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'capture_complete': capture.get('capture_complete'), 'errors': state['errors'],
            'minimum_captured_health': minimum, 'first_level9_sequence': level9,
            'player_attack_starts_after_level9': starts_after,
            'kills': report['kills'], 'kill_counts': report.get('kill_counts'),
            'initial': report['initial'], 'final_before_logout': report.get('final_before_logout'),
            'ending': report['session_ending'], 'timings': report['timings'],
            'total_seconds': report['total_seconds'], 'status': report['status'],
            'return_reached': (report.get('return', {}).get('travel') or {}).get('reached_goal_area')}


def database():
    line = next(line for line in CONFIG.read_text(encoding='utf-8').splitlines()
                if line.strip().startswith('CharacterDatabaseInfo'))
    host, port, user, password, db = line.split('"')[1].split(';')
    query = (f'SELECT guid,name,level,xp,health,online,playerFlags,map,position_x,position_y,position_z,money '
             f'FROM `{db}`.characters WHERE guid=9; '
             f'SELECT ci.slot,ii.itemEntry,ii.durability FROM `{db}`.character_inventory ci '
             f'JOIN `{db}`.item_instance ii ON ci.item=ii.guid WHERE ci.guid=9 AND ci.bag=0 AND ci.slot<19 ORDER BY ci.slot;')
    result = subprocess.run([MYSQL, '-h', host, '-P', port, '-u', user, '-N', '-B', '-e', query],
                            env={**os.environ, 'MYSQL_PWD': password}, capture_output=True, text=True,
                            timeout=60, check=True)
    return result.stdout.splitlines()


if __name__ == '__main__':
    summary = {'scope': 'offline batch=1 max_packets=100000; independent SELECT only',
               'runs': [audit(r) for r in ('level9_resume_20261111_dx', 'level9_resume_20261111_ec')],
               'database_rows': database()}
    with (FOLDER / 'level9_completion_independent_audit_20261111.json').open('x', encoding='utf-8') as handle:
        json.dump(summary, handle, indent=2)
    print(json.dumps(summary, indent=2))
