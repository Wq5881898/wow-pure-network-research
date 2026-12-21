"""Offline motion-replay/v1 export. Never opens a character session."""
import argparse
from contextlib import contextmanager
import json
import math
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def finite(x):
    return type(x) in (int, float) and math.isfinite(x)


def document(samples, map_id, source, name):
    if type(map_id) is not int or map_id < 0 or not samples:
        raise ValueError('missing map or samples')
    previous = 0
    for i, s in enumerate(samples):
        if type(s['t']) is not int or s['t'] < previous or (not i and s['t'] != 0):
            raise ValueError(f'invalid time at sample {i}')
        previous = s['t']
        if len(s['xyz']) != 3 or not all(map(finite, s['xyz'])):
            raise ValueError(f'invalid XYZ at sample {i}')
        for key in ('vxy', 'vz', 'ground_z', 'o'):
            if s.get(key) is not None and not finite(s[key]):
                raise ValueError(f'invalid {key} at sample {i}')
    result = dict(schema='motion-replay/v1', map_id=map_id, name=name,
                  duration_ms=previous, samples=samples)
    if source:
        result['source'] = source
    return result


def endpoints(report):
    """Use only returned endpoints. Route points are intentions, not measurements."""
    rows = []
    previous = None
    for i, move in enumerate(report['moves']):
        if not move.get('actual') or not finite(move.get('epoch')):
            previous = None
            continue
        if not rows:
            start = move['epoch']
        xyz = move['actual'][:3]
        row = dict(t=round((move['epoch'] - start) * 1000), xyz=xyz, seq=i,
                   origin='rpc_endpoint', state='unknown')
        if rows and (previous is None or not move.get('origin') or
                     math.dist(previous, move['origin'][:3]) > .15 or row['t']-rows[-1]['t'] > 5000):
            row['break_before'] = True
        rows.append(row)
        previous = xyz
    return rows


@contextmanager
def record_paths(backend, output):
    """Opt in on a NEW test backend, before open(). No change to drain or its packets."""
    original = backend.rpc
    with Path(output).open('x', encoding='utf-8') as stream:
        def recorded(method, params):
            if method != 'bridge.follow_path':
                return original(method, params)
            try:
                reply = original(method, {**params, 'recordMotion': True})
            except Exception:
                stream.write('[]\n')  # missing response: no evidence, never retry a movement
                stream.flush()
                raise
            body = reply.get('result') or {}
            raw = body.pop('motionJson', None)
            stream.write((raw or '[]') + '\n')
            stream.flush()
            return reply

        backend.rpc = recorded
        try:
            yield
        finally:
            backend.rpc = original


def sent(lines):
    rows = []
    mid = None
    for line in lines:
        block = json.loads(line)
        if not isinstance(block, list):
            raise ValueError('expected a list per FollowPath response')
        for i, raw in enumerate(block):
            if raw['origin'] != 'bridge_sent' or type(raw['t']) is not int:
                raise ValueError('unexpected source or timestamp')
            if not rows:
                mid, start = raw['map_id'], raw['t']
            if raw['map_id'] != mid:
                raise ValueError('split cross-map recordings before export')
            row = {k: raw[k] for k in ('xyz', 'o', 'state', 'origin', 'vz', 'vxy') if k in raw}
            row['t'] = raw['t'] - start
            if rows and (i == 0 or row['t'] - rows[-1]['t'] > 500):
                row['break_before'] = True
            rows.append(row)
    return mid, rows


def server_positions(trace):
    from agent_wow_worldstate import replay
    state = replay(trace)
    if state['errors']:
        raise ValueError('packet decode errors; reconcile before replay')
    times = {p['sequence']: p['monotonic_ms'] for p in trace['packets']}
    rows = []
    for event in state['event_log']:
        if event['kind'] == 'new_world':
            raise ValueError('split cross-map recordings before export')
        if str(event.get('guid')) != str(trace['self_guid']):
            continue
        teleported = event['kind'] == 'teleport_ack'
        pos = (event if teleported else event.get('movement') or {}).get('position_xyzo')
        if not pos:
            continue
        stamp = times[event['sequence']]
        if not rows:
            start = stamp
        row = dict(t=stamp-start, xyz=pos[:3], seq=event['sequence'], origin='server', state='unknown')
        if len(pos) >= 4:
            row['o'] = pos[3]
        if rows and (teleported or row['t']-rows[-1]['t'] > 500):
            row['break_before'] = True
        rows.append(row)
    return state['login']['map'], rows


def jump_model(trace, mmaps):
    """Counterfactual jump using recorded initial conditions, never a live flight trace."""
    from agent_wow_worldstate import replay
    from agent_wow_surface import create_default_motion_solver
    state = replay(trace)
    if state['errors'] or any(e['kind'] == 'new_world' for e in state['event_log']):
        raise ValueError('need a clean single-map trace')
    login = state['login']
    mid = login['map']
    xyz = login['position_xyzo'][:3]
    heading = login['position_xyzo'][3]
    movement = next(e['movement'] for e in state['event_log'] if str(e.get('guid')) == str(trace['self_guid'])
                    and (e.get('movement') or {}).get('speeds'))
    if math.dist(xyz, movement['position_xyzo'][:3]) > .15:
        raise ValueError('initial speed and position are not co-located')
    solver = create_default_motion_solver(mid, mmaps_dir=mmaps)
    if not solver or not solver.surface.terrain or not solver.surface.vmap:
        raise ValueError('real terrain and VMap required')
    try:
        return mid, model_rows(solver, xyz, heading, movement['speeds'][1])
    finally:
        solver.surface.close()


def model_rows(solver, xyz, heading, speed):
    path = solver.solve_jump_trajectory(xyz, heading=heading, xy_speed=speed, allow_swim=False)
    if not path.events or path.events[-1]['kind'] != 'fall_land' or path.sources[-1] not in ('map', 'vmap'):
        raise ValueError('no physically supported landing')
    rows = [dict(t=0, xyz=xyz, o=heading, origin='solver', state='jump',
                 vz=path.events[0]['vz0'], vxy=speed)]
    for i, point in enumerate(path.points):
        dt = path.fall_step_ms[i]
        pos = [point[k] for k in 'xyz']
        vxy = math.dist(pos[:2], rows[-1]['xyz'][:2]) * 1000 / dt
        vz = -path.fall_zspeeds[i]
        mode = 'jump' if path.states[i] == 'falling' and vz > 0 else path.states[i]
        rows.append(dict(t=rows[-1]['t']+dt, xyz=pos, vxy=vxy, vz=vz, origin='solver', state=mode))
    for row, surface in zip(rows, solver.surface.sample_batch([tuple(s['xyz']) for s in rows])):
        z, kind = solver._surface_contact_z(surface, row['xyz'][2], row['xyz'][2], None)
        if kind in ('map', 'vmap'):
            row['ground_z'] = z
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['endpoints', 'jump-model', 'sent', 'server'])
    parser.add_argument('input', type=Path)
    parser.add_argument('--map-id', type=int)
    parser.add_argument('--source')
    parser.add_argument('--leg', type=int, help='sent only: one FollowPath response, counted from 1')
    parser.add_argument('--mmaps', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.leg is not None and (args.mode != 'sent' or args.leg < 1):
        parser.error('--leg requires sent and a positive response number')
    if args.mode == 'sent':
        with args.input.open(encoding='utf-8') as stream:
            mid, rows = sent(line for i,line in enumerate(stream, 1) if args.leg is None or args.leg == i)
        name = 'Bridge submissions (not server confirmation)'
        if not rows:
            parser.error('no motion submissions for selection')
        if args.leg is not None:
            name += f' - leg {args.leg}'
        if args.mmaps:
            from agent_wow_surface import create_default_motion_solver
            solver = create_default_motion_solver(mid, mmaps_dir=args.mmaps)
            if not solver or not solver.surface.terrain or not solver.surface.vmap:
                parser.error('terrain and VMap required for support heights')
            try:
                for row, sm in zip(rows, solver.surface.sample_batch([tuple(s['xyz']) for s in rows])):
                    z = row['xyz'][2]
                    height, kind = solver._surface_contact_z(sm, z, z, None)
                    if kind in ('map', 'vmap'):
                        row['ground_z'] = height
            finally:
                solver.surface.close()
            name += ' (ground_z: offline terrain)'
    elif args.mode == 'server':
        mid, rows = server_positions(json.loads(args.input.read_bytes()))
        name = 'Server position events only'
    elif args.mode == 'endpoints':
        mid = args.map_id
        rows = endpoints(json.loads(args.input.read_bytes()))
        name = 'Recorded RPC endpoints only'
    else:
        mid, rows = jump_model(json.loads(args.input.read_bytes()), args.mmaps)
        name = 'SOLVER ONLY - jump from captured login position'
    if args.map_id is not None and mid != args.map_id:
        parser.error('map mismatch')
    obj = document(rows, mid, args.source, name)
    text = json.dumps(obj, allow_nan=False, ensure_ascii=False, indent=2)
    with args.output.open('x', encoding='utf-8') as out:
        out.write(text + '\n')
    print(args.output, name, len(rows), obj['duration_ms'], 'ms', sorted({r['state'] for r in rows}))


if __name__ == '__main__':
    main()
