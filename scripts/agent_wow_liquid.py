"""Outdoor AzerothCore MAPS v9 liquid/terrain sampling for movement modes."""
from functools import lru_cache
import math
from pathlib import Path
import struct


GRID_SIZE = 533.33333
SWIM_DEPTH = 2.031 * .75  # Reviewed for the stages' Orc male profile.


@lru_cache(maxsize=24)
def _terrain_tile(path):
    """Parse AzerothCore MAPS v9 MHGT + holes + optional MLIQ (works on dry tiles too)."""
    if not path.exists():
        return None
    data = path.read_bytes()
    magic, version, _, _, _, ho, hs, lo, ls, holes, hole_size = struct.unpack_from('<4s10I', data)
    if magic != b'MAPS' or version != 9:
        raise ValueError(f'unsupported terrain tile: {path.name}')
    if ho < 44 or ho + hs > len(data):
        raise ValueError(f'invalid terrain height section: {path.name}')
    if data[ho:ho + 4] != b'MHGT':
        raise ValueError(f'invalid terrain height header: {path.name}')
    hflags, base, maximum = struct.unpack_from('<Iff', data, ho + 4)
    heights = None
    scale = 1.0
    if not hflags & 1:
        fmt = 'H' if hflags & 2 else 'B' if hflags & 4 else 'f'
        if fmt != 'f':
            scale = (maximum - base) / (65535 if fmt == 'H' else 255)
        else:
            base = 0.0
        heights = struct.unpack_from(f'<{129**2 + 128**2}{fmt}', memoryview(data)[ho:ho + hs], 16)
    hole_grid = struct.unpack_from('<256H', data, holes) if holes and hole_size >= 512 else None

    liquid_info = None
    if lo or ls:
        if lo < 44 or lo + ls > len(data):
            raise ValueError(f'invalid terrain liquid section: {path.name}')
        liquid = memoryview(data)[lo:lo + ls]
        if liquid[:4] != b'MLIQ':
            raise ValueError(f'invalid terrain liquid header: {path.name}')
        flags, kind, _, ox, oy, width, height, level = struct.unpack_from('<BBHBBBBf', liquid, 4)
        kinds = None if flags & 1 else struct.unpack_from('<256B', liquid, 528)
        levels = None if flags & 2 else struct.unpack_from(f'<{width * height}f', liquid, 16 if flags & 1 else 784)
        liquid_info = (kind, kinds, ox, oy, width, height, level, levels)
    return base, scale, heights, hole_grid, liquid_info


@lru_cache(maxsize=24)
def _tile(path):
    parsed = _terrain_tile(path)
    if parsed is None:
        return None
    base, scale, heights, hole_grid, liquid_info = parsed
    if liquid_info is None:
        return None
    kind, kinds, ox, oy, width, height, level, levels = liquid_info
    return kind, kinds, ox, oy, width, height, level, levels, base, scale, heights, hole_grid


def _eval_mhgt_and_slope(heights, base, scale, fx, fy):
    """Return (ground_z, normal_z, slope_deg) from AzerothCore 4-triangle MHGT cell."""
    if heights is None:
        return base, 1.0, 0.0
    ix, iy = int(fx), int(fy)
    dx, dy = fx - ix, fy - iy
    i = ix * 129 + iy
    a, b, c, d = heights[i], heights[i + 129], heights[i + 1], heights[i + 130]
    mid = 2.0 * heights[129**2 + ix * 128 + iy]
    if dx + dy < 1.0:
        if dx > dy:
            h = a + (b - a) * dx + (mid - a - b) * dy
            dh_dx = (b - a) * scale
            dh_dy = (mid - a - b) * scale
        else:
            h = a + (mid - a - c) * dx + (c - a) * dy
            dh_dx = (mid - a - c) * scale
            dh_dy = (c - a) * scale
    else:
        if dx > dy:
            h = mid - d + (b + d - mid) * dx + (d - b) * dy
            dh_dx = (b + d - mid) * scale
            dh_dy = (d - b) * scale
        else:
            h = mid - d + (d - c) * dx + (c + d - mid) * dy
            dh_dx = (d - c) * scale
            dh_dy = (c + d - mid) * scale
    ground = base + scale * h
    cell_w = GRID_SIZE / 128.0
    gx_slope = dh_dx / cell_w
    gy_slope = dh_dy / cell_w
    normal_z = 1.0 / math.sqrt(1.0 + gx_slope * gx_slope + gy_slope * gy_slope)
    slope_deg = math.degrees(math.acos(max(0.0, min(1.0, normal_z))))
    return ground, normal_z, slope_deg


class OutdoorLiquidMap:
    """Use terrain depth, not Detour flags or creature animations, to choose swim."""

    def __init__(self, directory, map_id):
        self.directory = Path(directory)
        self.map_id = int(map_id)

    def terrain_sample(self, x, y):
        """Sample outdoor .map ground height, triangle slope, and optional liquid."""
        gx, gy = 32.0 - x / GRID_SIZE, 32.0 - y / GRID_SIZE
        tx, ty = math.floor(gx), math.floor(gy)
        parsed = _terrain_tile(self.directory / f'{self.map_id:03d}{tx:02d}{ty:02d}.map')
        if parsed is None:
            return None
        base, scale, heights, holes, liquid_info = parsed
        fx, fy = 128.0 * (gx - tx), 128.0 * (gy - ty)
        ix, iy = min(127, max(0, int(fx))), min(127, max(0, int(fy)))
        cell = (ix // 8) * 16 + iy // 8
        if holes and holes[cell] & (1 << ((ix % 8 // 2) + 4 * (iy % 8 // 2))):
            return None  # Terrain hole (cave entrance / dungeon portal).
        ground, normal_z, slope_deg = _eval_mhgt_and_slope(heights, base, scale, fx, fy)
        if not math.isfinite(ground):
            return None
        liquid_z = None
        liquid_kind = None
        water_depth = 0.0
        if liquid_info is not None:
            kind, kinds, ox, oy, width, height, level, levels = liquid_info
            k = kind if kinds is None else kinds[cell]
            lx, ly = ix - oy, iy - ox
            if k and (0 <= lx < height and 0 <= ly < width):
                surface = level if levels is None else levels[lx * width + ly]
                if math.isfinite(surface) and surface >= ground:
                    liquid_z = surface
                    liquid_kind = int(k)
                    water_depth = max(0.0, surface - ground)
        return {
            'ground_z': ground,
            'normal_z': normal_z,
            'slope_deg': slope_deg,
            'liquid_z': liquid_z,
            'liquid_kind': liquid_kind,
            'water_depth': water_depth,
        }

    def sample(self, x, y):
        gx, gy = 32 - x / GRID_SIZE, 32 - y / GRID_SIZE
        tx, ty = math.floor(gx), math.floor(gy)
        tile = _tile(self.directory / f'{self.map_id:03d}{tx:02d}{ty:02d}.map')
        if tile is None:
            return None
        kind, kinds, ox, oy, width, height, level, levels, base, scale, heights, holes = tile
        fx, fy = 128 * (gx - tx), 128 * (gy - ty)
        ix, iy = int(fx), int(fy)
        cell = (ix // 8) * 16 + iy // 8
        kind = kind if kinds is None else kinds[cell]
        lx, ly = ix - oy, iy - ox
        if not kind or not (0 <= lx < height and 0 <= ly < width):
            return None
        surface = level if levels is None else levels[lx * width + ly]
        if holes and holes[cell] & (1 << ((ix % 8 // 2) + 4 * (iy % 8 // 2))):
            return None  # Terrain hole; cannot assert that this cell has a walkable bottom.
        ground, _, _ = _eval_mhgt_and_slope(heights, base, scale, fx, fy)
        if not math.isfinite(surface) or not math.isfinite(ground) or surface < ground:
            return None
        return surface, ground, kind

    def swim_at(self, point):
        x, y, z = point
        water = self.sample(x, y)
        if not water:
            return False
        surface, floor, _ = water
        # Ignore a bridge well above the liquid and a separate level below terrain.
        return surface - floor > SWIM_DEPTH and floor - .8 <= z <= surface + 1.0


def swim_segments(origin, points, sample):
    """One flag per waypoint, for the leg leading to that waypoint."""
    modes = []
    for p in points:
        dest = tuple(p[k] for k in 'xyz')
        # Use the interior as well as the destination. Starting exactly on shore
        # must not mark the whole following deep-water leg as a land move.
        mid = tuple((a + z) * .5 for a, z in zip(origin, dest))
        modes.append(bool(sample(mid) or sample(dest)))
        origin = dest
    return modes
