"""Offline real-terrain sweep. No backend, character login, packet generation or movement RPC."""
import argparse
import json
import math
from collections import Counter
from itertools import product
from pathlib import Path

from motion_replay import ROOT, document, model_rows
from agent_wow_surface import (create_default_motion_solver, RACE_GENDER_COLLISION_HEIGHT,
                               WOW_TERMINAL_VELOCITY, WOW_GRAVITY)


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def sweep(solver, output):
    cases = []
    surface = solver.surface

    def case(kind, params, test):
        row = dict(kind=kind, params=params)
        try:
            row.update(test(**params))
            row['ok'] = True
        except Exception as exc:
            row.update(ok=False, error=str(exc))
        cases.append(row)

    def floor(x, y):
        return surface.terrain.terrain_sample(x, y)['ground_z']

    def drop(x, y, height, water=False):
        base = floor(x, y)
        start = [x, y, base+height]
        path, state, event = solver.solve_fall_segment(start, [x,y,base], xy_speed=0, allow_swim=True)
        check(not state.active and event and event['kind']==('enter_swim' if water else 'fall_land'), 'wrong terminal')
        check(all(p['falling'] for p in path[:-1]) and not path[-1]['falling'], 'premature landing')
        check(all(0 <= a-b <= 3 for a,b in zip([start[2]]+[p['z'] for p in path], [p['z'] for p in path])), 'invalid vertical step')
        check(all(abs(p['vz'])<=WOW_TERMINAL_VELOCITY+.001 for p in path), 'terminal speed')
        z = path[-1]['z']
        check(abs(z-(-solver.swim_submersion if water else base))<.005, 'support mismatch')
        distance = start[2]-z
        terminal_t = WOW_TERMINAL_VELOCITY / WOW_GRAVITY
        expected = math.sqrt(2*distance/WOW_GRAVITY)
        if expected > terminal_t:
            expected = terminal_t + (distance - WOW_TERMINAL_VELOCITY*terminal_t/2)/WOW_TERMINAL_VELOCITY
        error = event['fall_time_ms'] - expected*1000
        check(abs(error) <= 1, f'fall time deviation {error:.3f} ms')
        if height == 100:
            rows = [dict(t=0, xyz=start, state='falling', origin='solver', vz=0, vxy=0, ground_z=base)]
            for p in path:
                rows.append(dict(t=p['fall_time_ms'], xyz=[p[k] for k in 'xyz'], state=p['state'],
                                 origin='solver', vz=p['vz'], vxy=0, ground_z=base))
            label = 'water' if water else 'land'
            save(label, rows)
        return dict(terminal=event['kind'], time_ms=event['fall_time_ms'], error_ms=round(error,3), z=z)

    def save(label, rows):
        with (output / (label+'.json')).open('x') as f:
            json.dump(document(rows,1,'durotar','SOLVER ONLY - '+label),f,allow_nan=False)

    def jump(x, y, speed, angle):
        start = [x,y,floor(x,y)]
        rows = model_rows(solver,start,math.radians(angle),speed)
        check(all(math.isfinite(z) for r in rows for z in r['xyz']), 'invalid point')
        check(all(abs(a['xyz'][2]-b['xyz'][2]) <= 3 for a,b in zip(rows,rows[1:])), 'over 3 yd vertical step')
        end = rows[-1]
        check(abs(end['xyz'][2]-end['ground_z'])<.01, 'landing mismatch')
        slides = sum(r['state']=='sliding' for r in rows)
        check(all(b['vxy'] <= 14.001 for a,b in zip(rows,rows[1:]) if a['state']=='sliding'),
              'slide horizontal speed exceeds solver cap')
        if x==1413.74 and angle==0 and speed==7:
            check(slides>0,'missing cliff slide')
            save('cliff',rows)
        return dict(slides=slides, duration_ms=end['t'], apex=max(r['xyz'][2] for r in rows))

    def coast(race, gender):
        solver.bind_character_profile(race=race,gender=gender)
        ys = list(range(-5050,-5076,-1)) + list(range(-5074,-5049))
        pts = [dict(x=-860,y=y,z=floor(-860,y)) for y in ys]
        result = solver.solve_path(list(pts[0].values()),pts[1:],allow_swim=True,enable_gravity=True)
        states = [k for i,k in enumerate(result.states) if not i or k!=result.states[i-1]]
        check(states==['ground','wade','swim','wade','ground'],str(states))
        return dict(depth=solver.swim_depth, first_swim=result.points[result.states.index('swim')]['y'])

    solver.bind_character_profile(race=2,gender=0)
    for height in (.6, 1, 3, 6, 12, 20, 40, 80, 94, 100, 150, 200):
        case('drop',dict(x=-618.518,y=-4251.67,height=height),drop)
        if height >= 6:
            case('water',dict(x=-860,y=-5075,height=height,water=True),drop)
    for (x,y),speed,angle in product([(-618.518,-4251.67),(-428.494,-4256.327),(1413.74,-4125.341)],
                                     (0,2.5,7,11.2,14),range(0,360,45)):
        if speed or not angle:
            case('jump',dict(x=x,y=y,speed=speed,angle=angle),jump)
    for race,gender in RACE_GENDER_COLLISION_HEIGHT:
        case('coast',dict(race=race,gender=gender),coast)
    return cases


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name', help='new folder under results/pure_network')
    parser.add_argument('--mmaps',type=Path,default=Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'))
    args=parser.parse_args()
    if not args.name.replace('_','').isalnum():
        parser.error('expected an output name')
    folder=ROOT/'results/pure_network'/args.name
    solver=create_default_motion_solver(1,mmaps_dir=args.mmaps)
    check(solver and solver.surface.terrain and solver.surface.vmap,'missing real map data')
    folder.mkdir()
    try:
        cases=sweep(solver,folder)
    finally:
        solver.surface.close()
    with (folder/'report.json').open('x') as f:
        json.dump(dict(scope='offline only',cases=cases),f,indent=2,allow_nan=False)
    print(Counter((r['kind'],r['ok']) for r in cases))
    print('failures',Counter(r['error'] for r in cases if not r['ok']))
    raise SystemExit(int(any(not r['ok'] for r in cases)))
