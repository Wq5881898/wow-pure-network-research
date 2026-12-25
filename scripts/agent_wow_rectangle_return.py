"""Prepare a rectangle return using the movement bridge's horizontal steps."""
import math

from agent_wow_escape_control import _chunk_ok, _chunks

BRIDGE_MIN_HORIZONTAL_STEP = .001
# The historical route has a .507-yard seam. Keep the allowance narrow and
# reject larger height changes that need their own surface path.
MAX_VERTICAL_SEAM = .55


def xyz(point):
    return tuple(point[key] for key in 'xyz')


def saved_return_suffix(report, base, saved, accepted_prefix):
    """Recover a uniquely identified suffix from recorded accepted movement."""
    moves = report['moves']
    origin = next(m['actual'] for m in reversed(moves) if m['phase'] == 'migration')
    route = [dict(zip('xyz', p)) for p in [origin, *base['back'][1:]]]
    for move in moves:
        if move['phase'] not in ('search', 'approach'):
            continue
        if math.dist(origin, move['origin']) > .1:
            raise ValueError('recorded movement origin mismatch')
        origin_next = move['actual']
        prefix = accepted_prefix(move['points'], origin,
                                 [{'result': {'submittedPosition': origin_next}}])
        route = list(reversed(prefix)) + route
        origin = origin_next
    matches = [i for i, point in enumerate(route) if math.dist(saved, xyz(point)) < .01]
    if len(matches) != 1:
        raise ValueError('saved point does not uniquely identify the return suffix')
    return route[matches[0]:]


def return_chunks(points, origin, anchor, *, max_segment=7, max_total=7):
    """Remove small vertical-only interior seams; never drop the safe anchor."""
    seg_cap = min(15.0, float(max_segment))
    tot_cap = min(50.0, float(max_total))
    fixed = [dict(zip('xyz', origin[:3]))]
    for point in points:
        a, b = xyz(fixed[-1]), xyz(point)
        if not all(map(math.isfinite, b)):
            raise ValueError('nonfinite return point')
        if math.dist(a[:2], b[:2]) < BRIDGE_MIN_HORIZONTAL_STEP:
            if abs(a[2] - b[2]) > MAX_VERTICAL_SEAM:
                raise ValueError('unsupported vertical return seam')
            continue
        fixed.append(point)
    if math.dist(xyz(fixed[-1]), anchor) > .1:
        raise ValueError('return endpoint not covered')
    chunks = _chunks(fixed, origin, max_segment=seg_cap, max_total=tot_cap)
    here = origin
    for chunk in chunks:
        if not _chunk_ok(chunk, here, max_segment=seg_cap, max_total=tot_cap):
            raise ValueError('invalid return chunk')
        # A subdivided path can still introduce a point FollowPath skips.
        for point in chunk:
            b = xyz(point)
            if math.dist(here[:2], b[:2]) >= BRIDGE_MIN_HORIZONTAL_STEP:
                here = b
        if math.dist(here, xyz(chunk[-1])) > .1:
            raise ValueError('bridge would skip return chunk endpoint')
    if math.dist(here, anchor) > .1:
        raise ValueError('chunked return endpoint not covered')
    return chunks


def remaining_return_suffix(chunks):
    """Flatten `chunks[1:]` without repeating each chunk's leading boundary copy.

    `_chunks` starts every subsequent chunk with a copy of the previous chunk's
    final waypoint (`chunks[k][0] == chunks[k-1][-1]`). After `chunks[0]` lands
    at a surface-snapped `actual` position, keeping `chunks[1][0]` would place
    a stale pre-snap copy of the already-reached endpoint right after `actual`,
    creating a synthetic vertical-only seam whenever terrain Z differs from
    Detour voxel Z by more than `MAX_VERTICAL_SEAM`.
    """
    if len(chunks) <= 1:
        return []
    prev_end = xyz(chunks[0][-1])
    suffix = []
    for tail in chunks[1:]:
        if not tail:
            continue
        start_idx = 0
        if (
            len(tail) > 1
            and math.dist(xyz(tail[0]), prev_end) < BRIDGE_MIN_HORIZONTAL_STEP
        ):
            start_idx = 1
        suffix.extend(tail[start_idx:])
        prev_end = xyz(tail[-1])
    return suffix

