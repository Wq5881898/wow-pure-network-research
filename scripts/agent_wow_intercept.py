"""Short road-side intercept against a currently active linear spline."""
import math
import time

from agent_wow_combat_control import estimated_position
from agent_wow_direct_escape import shape, surface, xyz

SPEED = 5.6  # conservative submitted-path rate including short-block overhead
WAIT_MS = 2000
MAX_PATH = 24


def active_spline(obj, now):
    m = obj.get('server_motion') or {}
    if (
        m.get('stopped')
        or m.get('path_kind') != 'linear'
        or m.get('spline_flags', 0) & (0x800 | 0x80000 | 0x200)
        or not m.get('path_xyz')
        or m.get('source_sequence') is None
    ):
        return None
    end = m['received_monotonic_ms'] + m['duration_ms']
    return end if m['received_monotonic_ms'] <= now < end else None


def road_samples(plan):
    """Sample nearby offset anchors from the approved patrol surface."""
    for leg in plan['legs']:
        previous = None
        for p in leg:
            if previous is None or math.dist(previous, p) >= 1.5:
                yield p
                previous = p
    yield from plan.get('intercept_anchors', [])


def window(target, point, start, end, inside):
    for t in range(int(start), int(end) + 1, 200):
        pos, _ = estimated_position(target, t)
        if inside(pos) and 1.0 <= math.dist(point, pos) <= 4.3:
            return t, pos
    return None


def plan_intercept(backend, target, escape, plan, inside, clear, read_target):
    here = list(backend.submitted_position[:3])
    now = backend.stream_now()
    end = active_spline(target, now)
    if end is None:
        return None, 'no_active_supported_spline'
    seq = target['server_motion']['source_sequence']
    choices = []
    for p in road_samples(plan):
        length = math.dist(here, p)
        if not inside(p) or not 0.1 <= length <= MAX_PATH:
            continue
        arrival = now + 1500 + 1000 * length / SPEED
        w = window(target, p, arrival, min(end, arrival + WAIT_MS), inside)
        if w:
            choices.append((w[0], length, p))
    if not choices:
        return None, 'no_short_surface_anchor_in_arrival_window'
    for _, _, point in sorted(choices)[:2]:
        try:
            path = surface(backend, here, point)
        except RuntimeError as exc:
            return None, 'intercept_nav_rejected: ' + str(exc)
        pos = [xyz(p) for p in path]
        length = sum(math.dist(a, z) for a, z in zip([here] + pos, pos))
        if length > MAX_PATH or not all(map(inside, pos)):
            continue
        fresh = read_target()
        now = backend.stream_now()
        if not fresh or (fresh.get('server_motion') or {}).get('source_sequence') != seq:
            return None, 'spline_changed_before_move'
        end = active_spline(fresh, now)
        arrival = now + 1000 * length / SPEED
        w = window(fresh, pos[-1], arrival, min(end, arrival + WAIT_MS), inside) if end else None
        if not w:
            continue
        predicted_exit = list(reversed(path)) + escape['points']
        if not shape(predicted_exit, pos[-1], w[1], escape['safe_anchor'])[0]:
            continue
        if not clear(here, path, fresh) or not clear(pos[-1], predicted_exit, fresh):
            continue
        return {
            'path': path,
            'length': length,
            'spline_sequence': seq,
            'planned_contact_ms': w[0],
            'predicted_target': w[1],
            'point': pos[-1],
            'plan_epoch': time.time(),
        }, 'planned'
    return None, 'intercept_surface_window_shape_or_risk_rejected'
