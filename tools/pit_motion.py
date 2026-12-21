"""Bounded Orcw pit motion verification. Default is offline (WoWLab, repo root)."""
import argparse
import subprocess
import sys
import json
import math
import os
import time
from pathlib import Path

from motion_replay import ROOT, record_paths, sent, document

# WSL interop is optional. Keep credentials and both DB queries on Windows;
# the child requests a fresh snapshot while holding the two ownership locks.
if os.name == 'nt' and __name__ == '__main__':
    from agent_wow_db_gate import query_character_state
    with subprocess.Popen(['wsl.exe','-d','WoWLab','-u','wowlab','--cd',
                           '/mnt/c/APP/opencode/project/wow pure network','--','env','PIT_DB_PIPE=1',
                           'python3','-B','-u','tools/pit_motion.py',*sys.argv[1:]],
                          text=True,encoding='utf-8',stdin=subprocess.PIPE,stdout=subprocess.PIPE) as proc:
        for line in proc.stdout:
            if line.strip() == 'READ_ORCW_DB':
                print(json.dumps(query_character_state('11')), file=proc.stdin, flush=True)
            else:
                print(line,end='',flush=True)
        raise SystemExit(proc.wait())

import fcntl

os.environ.update(AGENT_WOW_CLI='/home/wowlab/wow-research/agent-wow-cli-local18',
                  AGENT_WOW_MMAPS='/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps',
                  AGENT_WOW_LOCAL_REALM_ID='1', AGENT_WOW_LOCAL_REALM_ADDRESS='127.0.0.1:8085',
                  AGENT_WOW_GRAVITY='1')
import agent_wow_session as session
from agent_wow_exit_recovery import finish_session
from agent_wow_surface import create_default_motion_solver, movement_control_block_reason
from agent_wow_surface_plan import hostile_entries_from_rows, load_world_rows
from leveling_chain import WORKER_LOCK_PATH, chain_lock_path, list_active_game_processes, query_live_db

def snapshot():
    if os.environ.get('PIT_DB_PIPE') != '1':
        return query_live_db('11')
    print('READ_ORCW_DB',flush=True)
    result=json.loads(input())
    if result['char_guid'] != '11' or abs(time.time()-result['epoch'])>10:
        raise RuntimeError('wrong or stale DB result')
    return result

session.folder = Path('/home/wowlab/wow-research/bridge-151077')
session.ensure_bridge_module = lambda: None
RESULTS = ROOT / 'results/pure_network'
PIT = (-421.1, -4262.9)


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def plan(solver, start, mode):
    # TC08 ramp, world XY only. Recompute every height from current .map and check VMap.
    terrain = solver.surface.terrain
    require(terrain and solver.surface.vmap, 'missing map or vmap')
    require(abs(terrain.terrain_sample(*start[:2])['ground_z'] - start[2]) < .1, 'start off terrain')
    if mode == 'jump':
        return solver.solve_jump_trajectory(start, heading=math.atan2(PIT[1]-start[1], PIT[0]-start[0]),
                                            xy_speed=7, allow_swim=False)
    if mode == 'runoff':
        heading = math.atan2(PIT[1]-start[1], PIT[0]-start[0])
        nodes = [(start[0]+6.5*math.cos(heading), start[1]+6.5*math.sin(heading))]
    else:
        nodes = [(-421.438,-4264.438), (-429.062,-4271.75), (-429.766,-4271.188), (-430,-4270.438)]
        nodes += ([(-430,-4263.438), (-429.65,-4262.65), (-429.2,-4262.2)] if mode == 'west' else
                  [(-430,-4261.688), (-429.766,-4260.812), (-429.188,-4260.188), (-426.756,-4257.676)])
    x,y = start[:2]
    points = []
    for a,b in nodes:
        count = math.ceil(math.hypot(a-x,b-y)/.5)
        for i in range(1,count+1):
            u,v = x+(a-x)*i/count, y+(b-y)*i/count
            points.append(dict(x=u,y=v,z=terrain.terrain_sample(u,v)['ground_z']))
        x,y = a,b
    return solver.solve_path(start, points, run_speed=7, enable_gravity=True, reject_steep_climb=True)


def review(solver, start, mode):
    arc = plan(solver, start, mode)
    end = [arc.points[-1][k] for k in 'xyz']
    require(not arc.end_fall_state.active and not any(arc.swim_segments) and
            set(arc.sources) <= {'map','vmap','gravity'}, 'unverified support')
    if mode in ('jump','runoff'):
        require(sum(e['kind']=='fall_land' for e in arc.events)==1 and math.dist(end[:2],PIT)<2
                and 0 < start[2]-end[2] < 8, 'unexpected drop or landing')
    else:
        require(not any(arc.fall_segments) and not arc.steep_steps, 'unsafe ramp')
    return arc,end


def guard(backend, hostile):
    state = backend.drain()
    me = state['self']
    require(str(me['guid'])=='11' and state['login']['map']==1 and not state['errors'] and
            state['transport_poll']['caught_up'] and me['in_combat'] is False and not me['ghost'] and
            me['health']==me['max_health']==146 and abs(me['run_speed']-7)<.01 and
            not movement_control_block_reason(backend), 'live identity, movement or health guard')
    for u in state['visible_objects']:
        if u.get('entry') in hostile and u.get('health',0)>0:
            pos = (u.get('movement') or {}).get('position_xyzo')
            require(pos and math.dist(pos[:2],PIT)>40, 'nearby hostile or unknown position')
    return list(backend.submitted_position[:3])


def run(live):
    db = snapshot()
    require(db['online']==0 and db['flags']==0 and db['map']==1 and db['health']==146
            and db['level']==5 and math.dist(db['position'][:2], PIT)<2, 'not offline at pit')
    modes = ('west','jump','northwest','runoff')
    solver = create_default_motion_solver(1,mmaps_dir=session.MMAPS)
    pos = db['position']
    try:
        for mode in modes:
            arc,pos = review(solver,pos,mode)
            print(mode, len(arc.points), pos, arc.events, flush=True)
    finally:
        solver.surface.close()
    if not live:
        return
    hostile = hostile_entries_from_rows(load_world_rows())
    run_id = 'pit_motion_' + str(time.time_ns())
    print(run_id, flush=True)
    log = RESULTS / (run_id+'.jsonl')
    b = session.PureNetworkBackend(run_id,self_guid='11')
    report = {'run_id':run_id,'db_before':db,'legs':[]}
    require(not list_active_game_processes() and snapshot()['online']==0,'owner active')
    try:
        b.open()
        with record_paths(b,log):
            expected = db['position']
            for mode in modes:
                start = guard(b,hostile)
                require(math.dist(start,expected)<.1,'start mismatch')
                arc,expected = review(b.surface_solver,start,mode)
                params = dict(points=arc.points,run=True)
                if any(arc.fall_segments):
                    params.update(fallSegments=arc.fall_segments,fallZspeeds=arc.fall_zspeeds,
                                  fallStepMs=arc.fall_step_ms,jumpStart=mode=='jump')
                reply = b.rpc('bridge.follow_path',params)
                require('error' not in reply,str(reply.get('error'))[:250])
                actual = reply['result']['submittedPosition'][:3]
                b.submitted_position = actual
                report['legs'].append(dict(mode=mode,actual=actual,expected=expected,events=arc.events))
                require(math.dist(actual,expected)<.05,'interrupted')
                time.sleep(.7)
                guard(b,hostile)
                print(mode,actual,flush=True)
        for _ in range(65):
            time.sleep(1)
            guard(b,hostile)
        report['safe65']=True
    except Exception as exc:
        report['error']=str(exc)[:250]
        raise
    finally:
        if b.session:
            finish_session(b,report=report,hold_ownership=True,finish_budget_seconds=0)
        report['db_after']=snapshot()
        with (RESULTS/(run_id+'_report.json')).open('x') as out:
            json.dump(report,out,default=str)
        print(report.get('session_ending',{}).get('closed_after'),report['db_after'],flush=True)
    after = report['db_after']
    require(report['session_ending']['closed_after']=='logout' and after['online']==0 and after['health']==146
            and after['flags']==0 and math.dist(after['position'],expected)<.1, 'postcheck failed')
    with log.open() as stream:
        mid,rows = sent(stream)
    require(mid==1 and len(rows)>4, 'missing motion capture')
    with (RESULTS/(run_id+'.json')).open('x') as out:
        json.dump(document(rows,mid,'durotar','Pit motion - Bridge submissions'),out,allow_nan=False,indent=2)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true')
    args=parser.parse_args()
    with chain_lock_path('11').open('a+') as chain, WORKER_LOCK_PATH.open('a+') as worker:
        for handle in (chain,worker):
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        run(args.live)
