"""Build an offline validated ground corridor; no game session is opened."""
import json
import math
import sys
from pathlib import Path
from agent_wow_session import PureNetworkBackend
from agent_wow_travel import prepare_return, plan_leg

ROOT = Path(__file__).resolve().parents[1]


def build(start, goal, radius=20.0, legs=40, label='corridor'):
    backend = PureNetworkBackend('offline_corridor')
    backend.submitted_position = list(start)
    corridor = [list(start)]
    used = []
    for index in range(legs):
        here = list(corridor[-1])
        if math.dist(here[:3], list(goal)) <= 5:
            break
        leg = plan_leg(backend, goal, radius=radius, allow_detour=False)
        if leg is None:
            raise RuntimeError(f'no walkable leg at {here}')
        points = leg['points']
        combined, reverse = prepare_return(backend, corridor, points)
        corridor = [list(p) for p in combined]
        used.append({'index': index, 'length': leg['length'], 'end': leg['end'],
                     'progress': leg['progress']})
    return {'label': label, 'status': 'PASS', 'start': list(start), 'goal': list(goal),
            'end': corridor[-1], 'legs': used, 'path': corridor,
            'length': sum(math.dist(a[:3], b[:3]) for a, b in zip(corridor, corridor[1:]))}


def main():
    start = [float(v) for v in sys.argv[1].split(',')]
    goal = [float(v) for v in sys.argv[2].split(',')]
    out = Path(sys.argv[3])
    radius = float(sys.argv[4]) if len(sys.argv) > 4 else 20.0
    data = build(start, goal, radius=radius, label=out.stem)
    if out.exists():
        raise SystemExit('output exists')
    out.write_text(json.dumps(data), encoding='utf-8')
    print(json.dumps({'start': data['start'], 'end': data['end'], 'legs': len(data['legs']),
                      'points': len(data['path']), 'length': round(data['length'], 1),
                      'file': str(out)}))


if __name__ == '__main__':
    main()
