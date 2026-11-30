"""Independent read-only DB gate parameterized by character GUID.

Credentials never leave the process. Works on Windows (where MySQL CLI runs)
and returns structured character state for pre-launch and post-logout checks.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))


def query_character_state(char_guid='9', timeout=15):
    from leveling_run import MYSQL, database_settings
    from xp_targets import database_settings as world_settings

    guid_text = str(char_guid).strip()
    if not guid_text.isdigit():
        raise ValueError(f'char_guid must be a positive integer, got {char_guid!r}')
    guid_int = int(guid_text)

    host, port, user, password, char_db = database_settings()
    world_db = world_settings()[4]
    sql = (
        f"SELECT level,xp,health,online,playerFlags,map,position_x,position_y,position_z,race,class "
        f"FROM `{char_db}`.characters WHERE guid={guid_int};\n"
        f"SELECT COALESCE(MIN(ii.durability/t.MaxDurability), 1.0) "
        f"FROM `{char_db}`.character_inventory ci "
        f"JOIN `{char_db}`.item_instance ii ON ci.item=ii.guid "
        f"JOIN `{world_db}`.item_template t ON t.entry=ii.itemEntry "
        f"WHERE ci.guid={guid_int} AND ci.bag=0 AND ci.slot<19 AND t.MaxDurability>0;"
    )
    proc = subprocess.run(
        [MYSQL, '-h', host, '-P', port, '-u', user, '-N', '-B', '-e', sql],
        cwd=str(ROOT),
        env=dict(os.environ, MYSQL_PWD=password),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode:
        raise RuntimeError(f'independent DB query failed (rc={proc.returncode})')
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        raise RuntimeError(f'character guid={guid_int} not found in characters database')
    v = lines[0].split('\t')
    dur_raw = lines[1].strip()
    dur_ratio = 1.0 if dur_raw in ('', 'NULL') else float(dur_raw)
    return {
        'epoch': time.time(),
        'char_guid': str(guid_int),
        'level': int(v[0]),
        'xp': int(v[1]),
        'health': int(v[2]),
        'online': int(v[3]),
        'flags': int(v[4]),
        'map': int(v[5]),
        'position': [float(v[6]), float(v[7]), float(v[8])],
        'race': int(v[9]),
        'class_id': int(v[10]),
        'durability_ratio': dur_ratio,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--char-guid', default='9', help='Character GUID to inspect (default: 9)')
    args = parser.parse_args()
    print(json.dumps(query_character_state(args.char_guid)))


if __name__ == '__main__':
    main()
