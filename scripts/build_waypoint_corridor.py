"""Build a corridor through explicit waypoints; each hop is validated on its own."""
import json
import math
import sys
from pathlib import Path
from agent_wow_session import PureNetworkBackend
from agent_wow_travel import _bridge_limits_ok


def hop(backend, start, goal, require_reverse=True):
    raw = backend._nav(list(start), list(goal))
    surface = raw.get('surface_samples') or raw['waypoints']
    points = backend._densify({**raw, 'waypoints': surface}, list(start), slope_tolerance=.7)
    if not points:
        raise RuntimeError('no densified points')
    ok, reason = _bridge_limits_ok(points, list(start))
    if not ok:
        raise RuntimeError('bridge limits: ' + str(reason))
    end = [points[-1]['x'], points[-1]['y'], points[-1]['z']]
    if math.dist(end, list(goal)) > 6:
        raise RuntimeError(f'endpoint {end} far from goal {goal}')
    if require_reverse:
        reverse_raw = backend._nav(end, list(start))
        reverse = backend._densify(
            {**reverse_raw,
             'waypoints': reverse_raw.get('surface_samples') or reverse_raw['waypoints']},
            end, slope_tolerance=.7)
        if not reverse or math.dist([reverse[-1]['x'], reverse[-1]['y'], reverse[-1]['z']],
                                    list(start)) > 6:
            raise RuntimeError('reverse leg does not reach the start')
    return [[p['x'], p['y'], p['z']] for p in points]


def main():
    waypoints = [[float(v) for v in part.split(',')] for part in sys.argv[1].split(';')]
    out = Path(sys.argv[2])
    if out.exists():
        raise SystemExit('output exists')
    backend = PureNetworkBackend('offline_corridor')
    require_reverse = '--no-reverse' not in sys.argv
    path = [waypoints[0]]
    for index in range(len(waypoints) - 1):
        segment = hop(backend, path[-1], waypoints[index + 1], require_reverse=require_reverse)
        path.extend(segment)
    data = {'label': out.stem, 'status': 'PASS', 'start': path[0], 'goal': path[-1],
            'waypoints': waypoints, 'points': len(path), 'path': path,
            'length': sum(math.dist(a[:3], b[:3]) for a, b in zip(path, path[1:]))}
    out.write_text(json.dumps(data), encoding='utf-8')
    print(json.dumps({'start': data['start'], 'end': data['goal'], 'points': data['points'],
                      'length': round(data['length'], 1), 'file': str(out)}))


if __name__ == '__main__':
    main()
