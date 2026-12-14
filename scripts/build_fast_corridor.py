"""Fast offline corridor: one nav query, surface densify, bridge limits, reverse check."""
import json
import math
import sys
from pathlib import Path
from agent_wow_session import PureNetworkBackend
from agent_wow_travel import _bridge_limits_ok


def build(start, goal, label='corridor'):
    backend = PureNetworkBackend('offline_corridor')
    raw = backend._nav(list(start), list(goal))
    surface = raw.get('surface_samples') or raw['waypoints']
    points = backend._densify({**raw, 'waypoints': surface}, list(start), slope_tolerance=.7)
    if not points:
        raise RuntimeError('no densified points')
    ok, reason = _bridge_limits_ok(points, list(start))
    if not ok:
        raise RuntimeError('bridge limits: ' + str(reason))
    end = [points[-1]['x'], points[-1]['y'], points[-1]['z']]
    if math.dist(end, list(goal)) > 5:
        raise RuntimeError(f'endpoint {end} far from goal {goal}')
    reverse_raw = backend._nav(end, list(start))
    reverse_surface = reverse_raw.get('surface_samples') or reverse_raw['waypoints']
    reverse = backend._densify({**reverse_raw, 'waypoints': reverse_surface}, end, slope_tolerance=.7)
    if not reverse or math.dist([reverse[-1]['x'], reverse[-1]['y'], reverse[-1]['z']], list(start)) > 5:
        raise RuntimeError('reverse leg does not reach the start')
    path = [list(start)] + [[p['x'], p['y'], p['z']] for p in points]
    return {'label': label, 'status': 'PASS', 'start': list(start), 'goal': list(goal),
            'end': end, 'reverse_end': [reverse[-1]['x'], reverse[-1]['y'], reverse[-1]['z']],
            'length': sum(math.dist(a[:3], b[:3]) for a, b in zip(path, path[1:])),
            'points': len(path), 'path': path}


def main():
    start = [float(v) for v in sys.argv[1].split(',')]
    goal = [float(v) for v in sys.argv[2].split(',')]
    out = Path(sys.argv[3])
    if out.exists():
        raise SystemExit('output exists')
    data = build(start, goal, label=out.stem)
    out.write_text(json.dumps(data), encoding='utf-8')
    print(json.dumps({'start': data['start'], 'end': data['end'], 'points': data['points'],
                      'length': round(data['length'], 1), 'file': str(out)}))


if __name__ == '__main__':
    main()
