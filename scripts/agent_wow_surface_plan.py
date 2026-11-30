"""Reusable offline surface path builder and static hostile corridor screener."""
import json
import os
import subprocess
from pathlib import Path

from agent_wow_direct_escape import surface, xyz
from agent_wow_field_guard import segment_distance
from agent_wow_session import PureNetworkBackend
from read_spell_dbc import DBC, load_dbc, read_format

DEFAULT_MMAPS = '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'
DEFAULT_WORLD_ROWS = (
    Path('data/world_creatures_map1.json'),
    Path('.cache/region_world_rows.json'),
)


def load_world_rows(world_rows_file=None):
    candidates = [Path(world_rows_file)] if world_rows_file else []
    candidates.extend(DEFAULT_WORLD_ROWS)
    for path in candidates:
        if path and path.is_file():
            return json.loads(path.read_text(encoding='utf-8'))
    raise FileNotFoundError(
        'No world creature rows found; checked: ' + ', '.join(str(p) for p in candidates)
    )


def load_faction_table():
    return {
        row[0]: row
        for row in load_dbc(DBC / 'FactionTemplate.dbc', read_format('FactionTemplateEntryfmt'))[0]
    }


def hostile_entries_from_rows(rows, factions=None):
    fs = load_faction_table() if factions is None else factions
    return {
        r['entry']
        for r in rows
        if r.get('type') != 8 and r.get('faction') in fs and (fs[r['faction']][5] & 5 or 2 in fs[r['faction']][6:10])
    }


class OfflineSurfaceNav:
    _densify = staticmethod(PureNetworkBackend._densify)

    def __init__(self, map_id=1, nav_bin=None, mmaps=None):
        self.map_id = int(map_id)
        self.nav_bin = str(nav_bin or os.environ.get('AGENT_WOW_NAV', '.cache/region_nav_review_candidate'))
        self.mmaps = str(mmaps or os.environ.get('AGENT_WOW_MMAPS', DEFAULT_MMAPS))

    def _nav(self, a, z):
        proc = subprocess.run(
            [self.nav_bin, self.mmaps, str(self.map_id), *map(str, a[:3]), *map(str, z[:3])],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode:
            raise RuntimeError(proc.stderr.strip())
        return json.loads(proc.stdout)


def path(a, b, *, map_id=1, nav=None):
    runner = nav or OfflineSurfaceNav(map_id=map_id)
    return [xyz(p) for p in surface(runner, a, b)]


def blockers(ps, *, rows=None, factions=None, player_level=18, world_rows_file=None):
    spawn_rows = load_world_rows(world_rows_file) if rows is None else rows
    fs = load_faction_table() if factions is None else factions
    limits = [(min(p[i] for p in ps) - 75, max(p[i] for p in ps) + 75) for i in range(2)]
    out = []
    for r in spawn_rows:
        if 'x' not in r or 'y' not in r or 'z' not in r:
            continue
        f = fs.get(r['faction'])
        if not f:
            continue
        p = [r['x'], r['y'], r['z']]
        if (
            r.get('type') == 8
            or not (f[5] & 5 or 2 in f[6:10])
            or any(not lo <= p[i] <= hi for i, (lo, hi) in enumerate(limits))
        ):
            continue
        gap = min(segment_distance(p, a, b) for a, b in zip(ps, ps[1:]))
        gate = max(5, min(45, 18 + r['max'] - int(player_level))) + 3 + r.get('wander', 0)
        if gap < gate:
            out.append({'guid': r['guid'], 'entry': r['entry'], 'gap': gap, 'limit': gate})
    return out
