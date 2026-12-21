"""Read-only terrain and Detour inputs for the route editor."""
import json
import sys
import struct
import math
from functools import lru_cache
from pathlib import Path

from agent_wow_liquid import OutdoorLiquidMap

WINTERSPRING_NORTH = 'winterspring-north'
REGIONS = {
    WINTERSPRING_NORTH: (6860, 8020, -5160, -4260),
    'dustwallow': (-5500, -2100, -6950, -2200),
    'brackenwall': (-3775, -2800, -3375, -2450),
    'winterspring-everlook': (6400, 7250, -5550, -3850),
    'winterspring-south': (4600, 6500, -5500, -4050),
    'winterspring': (4500, 8200, -5900, -3200),
    'tanaris': (-12800, -5350, -6400, -1025),
    'gadgetzan': (-7525, -6900, -3900, -3300),
    'azshara': (1050, 6400, -8550, -3625),
    'valormok': (3150, 3775, -4600, -4200),
    'bearshead': (3675, 4550, -5500, -4800),
    'stranglethorn': (-16000, -11180, -2140, 4280),
    'stranglethorn-north': (-12600, -11100, -975, 1400),
    'duskwood': (-11340, -9860, -1800, 780),
    'westfall': (-11940, -6380, 320, 3740),
    'western-plaguelands': (480, 3280, -3180, -280),
    'barrens': (-5140, 1700, -6940, -720),
    'ashenvale': (1220, 4280, -4080, 3740),
    'elwynn': (-10200, -7980, -1740, 1080),
    'durotar': (-1940, 2400, -8540, -3220),
    'stormwind': (-9335, -7995, 195, 2135),
    'orgrimmar': (1395, 2270, -4970, -3865),
}
EASTERN_REGIONS = {'stranglethorn', 'stranglethorn-north', 'duskwood', 'westfall',
                   'western-plaguelands', 'elwynn', 'stormwind'}
OVERVIEW_REGIONS = {'winterspring', 'dustwallow', 'tanaris', 'azshara', 'barrens', 'ashenvale',
                    'stranglethorn', 'duskwood', 'westfall', 'western-plaguelands', 'elwynn', 'durotar'}


def region_map_id(region):
    return 0 if region in EASTERN_REGIONS else 1


@lru_cache(maxsize=1)
def terrain(region=WINTERSPRING_NORTH):
    maps = Path('C:/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    source = OutdoorLiquidMap(maps, region_map_id(region))
    x0, x1, y0, y1 = REGIONS[region]
    step = 20 if region in OVERVIEW_REGIONS else 5
    rows = []
    for x in range(x0, x1 + 1, step):
        row = []
        for y in range(y0, y1 + 1, step):
            p = source.terrain_sample(x, y)
            row.append([round(p['ground_z'], 2), p['slope_deg'], round(p['water_depth'], 1)] if p else None)
        rows.append(row)
    return dict(x=x0, y=y0, step=step, rows=rows, cells=terrain_cells(rows, step))


def terrain_cells(rows, step):
    """Use the same diagonal and heights as the preview mesh; average its two slope angles."""
    cells = []
    for top, bottom in zip(rows, rows[1:]):
        line = []
        for a, c, b, d in zip(top, top[1:], bottom, bottom[1:]):
            if any(p is None for p in (a, b, c, d)):
                line.append(None)
                continue
            za, zb, zc, zd = (p[0] for p in (a, b, c, d))
            angle1 = math.degrees(math.atan2(math.hypot(zb-za, zc-za), step))
            angle2 = math.degrees(math.atan2(math.hypot(zd-zc, zd-zb), step))
            line.append([(angle1 + angle2) / 2, sum(p[2]>0 for p in (a,b,c,d))>=3])
        cells.append(line)
    return cells


@lru_cache(maxsize=1)
def obstacles(region=WINTERSPRING_NORTH):
    directory = Path('C:/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/vmaps')
    x0,x1,y0,y1 = REGIONS[region]
    half = 32 * 533.33333
    seen, result, models = set(), [], {}
    for tx in range(int(32-x1/533.33333),int(32-x0/533.33333)+1):
        for ty in range(int(32-y1/533.33333),int(32-y0/533.33333)+1):
            tile = directory / f'{region_map_id(region):03d}_{ty:02d}_{tx:02d}.vmtile'
            if not tile.is_file():
                continue
            data=tile.read_bytes()
            if data[:8] != b'VMAP_4.8':
                raise ValueError('Unsupported VMap version')
            offset=12
            for _ in range(struct.unpack_from('<I',data,8)[0]):
                flags,_,guid=struct.unpack_from('<IHI',data,offset)
                px,py,pz,rx,ry,rz,scale=struct.unpack_from('<7f',data,offset+10)
                offset+=38
                bound=struct.unpack_from('<6f',data,offset) if flags&4 else None
                offset+=24 if bound else 0
                n=struct.unpack_from('<I',data,offset)[0]
                name=data[offset+4:offset+4+n].decode(errors='replace')
                offset+=8+n
                if guid in seen or not bound:
                    continue
                a,b,c,d,e,f=bound
                box=[half-d,half-e,c,half-a,half-b,f]
                if box[0]<=x1 and box[3]>=x0 and box[1]<=y1 and box[4]>=y0:
                    seen.add(guid)
                    if name not in models:
                        file = directory / (name + '.vmo')
                        models[name] = collision_mesh(file.read_bytes()) if file.is_file() else None
                    result.append(dict(box=box,name=name,pos=[half-px,half-py,pz],rot=list(map(math.radians,[rz,rx,ry])),scale=scale))
    return dict(instances=result, models=models)


def collision_mesh(data):
    if data[:12] != b'VMAP_4.8WMOD' or data[20:24] != b'GMOD':
        return None
    offset = 28
    vertices, indices = [], []
    count, = struct.unpack_from('<I', data, 24)
    for _ in range(count):
        offset += 32
        if data[offset:offset+4] != b'VERT':
            raise ValueError('Expected VERT')
        n, = struct.unpack_from('<I',data,offset+8)
        offset += 12
        if not n:
            continue
        base = len(vertices)//3
        vertices.extend(round(v,3) for v in struct.unpack_from(f'<{3*n}f',data,offset))
        offset += 12*n
        if data[offset:offset+4] != b'TRIM':
            raise ValueError('Expected TRIM')
        n, = struct.unpack_from('<I',data,offset+8)
        offset += 12
        indices.extend(base+i for i in struct.unpack_from(f'<{3*n}I',data,offset))
        offset += 12*n
        if data[offset:offset+4] != b'MBIH':
            raise ValueError('Expected MBIH')
        offset += 28
        for _ in range(2):
            n, = struct.unpack_from('<I',data,offset)
            offset += 4+4*n
        if data[offset:offset+4] != b'LIQU':
            raise ValueError('Expected LIQU')
        n, = struct.unpack_from('<I',data,offset+4)
        offset += 8+n
    return dict(vertices=vertices, indices=indices) if indices else None


if __name__ == '__main__':
    from leveling_chain import _query_detour_surface_path

    a, b = json.load(sys.stdin)
    try:
        print(json.dumps(dict(points=_query_detour_surface_path(a, b, map_id=int(sys.argv[1]) if len(sys.argv)>1 else 1, timeout=15))))
    except (RuntimeError, OSError) as e:
        print(json.dumps(dict(error=str(e))))
