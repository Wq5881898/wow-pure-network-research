"""Bind escape to accepted movement prefixes, including early combat stops."""
import math
from agent_wow_escape_control import _chunks, _chunk_ok


def xyz(point):
    return [point[k] for k in ('x', 'y', 'z')] if isinstance(point, dict) else list(point[:3])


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
        matches = [
            i for i in range(cursor, len(points))
            if math.dist(xyz(points[i]), landing[:3]) <= 0.1
        ]
        if not matches:
            raise RuntimeError('landing is not on submitted path')
        end = min(matches)
        visited.extend(dict(p) for p in points[cursor:end + 1])
        visited[-1] = dict(zip(('x', 'y', 'z'), landing[:3]))
        cursor = end + 1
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
