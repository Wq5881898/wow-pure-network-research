"""Bind escape to accepted movement prefixes, including early combat stops."""
import math
from agent_wow_escape_control import _chunks, _chunk_ok

VERTEX_MATCH_TOL = 0.1
SEGMENT_MATCH_TOL = 0.12


def xyz(point):
    return [point[k] for k in ('x', 'y', 'z')] if isinstance(point, dict) else list(point[:3])


def _project_point_to_segment(point, a, b):
    """Project 3D `point` onto closed segment `[a, b]`; require `t in [0, 1]`."""
    vx, vy, vz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    seg_len_sq = vx * vx + vy * vy + vz * vz
    if seg_len_sq <= 1e-12:
        return 0.0, math.dist(point, a)
    t = ((point[0] - a[0]) * vx + (point[1] - a[1]) * vy + (point[2] - a[2]) * vz) / seg_len_sq
    if t < 0.0 or t > 1.0:
        return None, float('inf')
    proj = (a[0] + t * vx, a[1] + t * vy, a[2] + t * vz)
    return t, math.dist(point, proj)


def find_polyline_landing(
    points,
    origin,
    landing,
    *,
    cursor=0,
    vertex_tol=VERTEX_MATCH_TOL,
    segment_tol=SEGMENT_MATCH_TOL,
):
    """Locate `landing` on `points[cursor:]` by vertex match or strict 3D segment projection.

    Returns:
      ('vertex', i)  if `landing` is within `vertex_tol` of `points[i]`;
      ('segment', i) if `landing` projects onto `[prev, points[i]]` with `t in [0, 1]`
                     and 3D perpendicular distance <= `segment_tol`;
      (None, None)   if `landing` is off-path or non-finite.
    """
    land = xyz(landing)
    if len(land) < 3 or not all(math.isfinite(c) for c in land):
        return None, None
    matches = [
        i for i in range(cursor, len(points))
        if math.dist(xyz(points[i]), land) <= vertex_tol
    ]
    if matches:
        return 'vertex', min(matches)
    prev = xyz(origin)
    if len(prev) < 3 or not all(math.isfinite(c) for c in prev):
        return None, None
    for i in range(cursor, len(points)):
        curr = xyz(points[i])
        if len(curr) < 3 or not all(math.isfinite(c) for c in curr):
            continue
        t, dist = _project_point_to_segment(land, prev, curr)
        if t is not None and dist <= segment_tol:
            return 'segment', i
        prev = curr
    return None, None


def remaining_polyline_after_landing(
    points,
    origin,
    landing,
    *,
    vertex_tol=VERTEX_MATCH_TOL,
    segment_tol=SEGMENT_MATCH_TOL,
):
    """Return unwalked suffix of `points` after `landing`, or None if `landing` is off-path."""
    kind, idx = find_polyline_landing(
        points, origin, landing, cursor=0, vertex_tol=vertex_tol, segment_tol=segment_tol,
    )
    if kind is None:
        return None
    if kind == 'vertex':
        return [dict(p) for p in points[idx + 1:]]
    return [dict(p) for p in points[idx:]]


def accepted_prefix(points, origin, replies):
    """Never reverse an unsent tail or invent a connector to a landing."""
    visited = [dict(zip(('x', 'y', 'z'), origin[:3]))]
    cursor = 0
    for reply in replies:
        if 'error' in reply:
            break
        landing = (reply.get('result') or {}).get('submittedPosition')
        if landing is None:
            raise RuntimeError('accepted movement missing submitted position')
        land = xyz(landing)
        kind, end = find_polyline_landing(points, visited[-1], land, cursor=cursor)
        if kind is None:
            raise RuntimeError('landing is not on submitted path')
        if kind == 'vertex':
            visited.extend(dict(p) for p in points[cursor:end + 1])
            visited[-1] = dict(zip(('x', 'y', 'z'), land))
            cursor = end + 1
        else:
            visited.extend(dict(p) for p in points[cursor:end])
            visited.append(dict(zip(('x', 'y', 'z'), land)))
            cursor = end
    return visited


def bind_reverse(base, visited, actual):
    if math.dist(xyz(visited[-1]), actual[:3]) > 0.1:
        raise RuntimeError('actual landing differs from accepted prefix')
    if math.dist(xyz(visited[0]), base['origin'][:3]) > 0.1:
        raise RuntimeError('accepted prefix does not join prepared escape')
    points = list(reversed(visited)) + list(base['points'])
    if not base.get('safe_anchor') or math.dist(xyz(points[-1]), base['safe_anchor'][:3]) > 0.1:
        raise RuntimeError('escape does not end at safe anchor')
    previous = list(actual[:3])
    chunks = _chunks(points, previous)
    for chunk in chunks:
        if not _chunk_ok(chunk, previous):
            raise RuntimeError('escape bridge discontinuity')
        previous = xyz(chunk[-1])
    if not chunks or math.dist(previous, xyz(points[-1])) > 0.1:
        raise RuntimeError('escape endpoint not covered')
    return {
        **base,
        'origin': list(actual[:3]),
        'points': points,
        'source': 'accepted movement prefix reversed onto prepared escape',
    }
