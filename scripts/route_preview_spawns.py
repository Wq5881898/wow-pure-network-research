"""Configured creature spawns, assigned to zones using server terrain AREA data."""
from functools import lru_cache
from pathlib import Path
import math
import struct
import time

from agent_wow_liquid import GRID_SIZE
from leveling_ops import _run_world_tsv
from plan_rectangle_area import attackable_factions

DATA = Path('C:/Azerothcore/azerothcore-wotlk/build/bin/Debug/data')


def zone_areas(zone, continent):
    data = (DATA / 'dbc/AreaTable.dbc').read_bytes()
    magic, count, fields, stride, _ = struct.unpack_from('<4s4I', data)
    if magic != b'WDBC' or fields < 3 or stride < 12 or len(data) < 20 + stride * count:
        raise ValueError('Invalid AreaTable.dbc')
    return {zone} | {area for area, map_id, parent in (
        struct.unpack_from('<3I', data, 20 + i * stride) for i in range(count)
    ) if map_id == continent and parent == zone}


@lru_cache(maxsize=128)
def area_tile(path):
    with path.open('rb') as f:
        magic, version, _, offset, size = struct.unpack('<4s4I', f.read(20))
        if magic != b'MAPS' or version != 9:
            raise ValueError('Unsupported .map header')
        if not size:
            return ()
        f.seek(offset)
        chunk = f.read(size)
    magic, flags, area = struct.unpack_from('<4sHH', chunk)
    if magic != b'AREA':
        raise ValueError('Invalid .map AREA section')
    return (area,) if flags & 1 else struct.unpack_from('<256H', chunk, 8)


def zone_tiles(areas, continent):
    result = {}
    for path in (DATA / 'maps').glob(f'{continent:03d}????.map'):
        grid = area_tile(path)
        if not areas.isdisjoint(grid):
            result[int(path.stem[3:5]), int(path.stem[5:7])] = grid
    return result


@lru_cache(maxsize=6)
def _load_spawns(zone, continent, bucket):
    areas = zone_areas(zone, continent)
    tiles = zone_tiles(areas, continent)
    if not tiles:
        raise ValueError('No zone AREA tiles found')
    tx, ty = zip(*tiles)
    bounds = [(31-max(t))*GRID_SIZE for t in (tx, ty)] + [(32-min(t))*GRID_SIZE for t in (tx, ty)]
    x0, y0, x1, y1 = bounds
    factions = ','.join(str(int(f)) for f in attackable_factions()) or '0'
    npc = 'COALESCE(NULLIF(c.npcflag,0),t.npcflag) <> 0'
    sql = (f'SELECT c.position_x,c.position_y,c.position_z,MAX({npc}) FROM creature c '
           f'JOIN creature_template t ON t.entry IN (c.id1,c.id2,c.id3) '
           f'WHERE c.map={continent} AND c.spawnMask & 1 AND ({npc} OR (t.type<>8 AND t.faction IN ({factions}))) '
           f'AND c.position_x BETWEEN {x0} AND {x1} AND c.position_y BETWEEN {y0} AND {y1} '
           'GROUP BY c.position_x,c.position_y,c.position_z')
    points = []
    for row in _run_world_tsv(sql):
        x,y,z = map(float,row[:3])
        gx,gy = 32-x/GRID_SIZE,32-y/GRID_SIZE
        grid = tiles.get((math.floor(gx),math.floor(gy)))
        if grid and grid[0 if len(grid)==1 else (int(gx*16)&15)*16+(int(gy*16)&15)] in areas:
            points.append([x,y,z,bool(int(row[3]))])
    return points


def configured_spawns(zone, continent=1):
    return _load_spawns(zone, continent, int(time.monotonic()//300))
