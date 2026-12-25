"""WoWLab: isolated Asq login or one bounded physics probe, using a tmpfs profile."""
import fcntl
import json
import math
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from leveling_chain import WORKER_LOCK_PATH, chain_lock_path, list_active_game_processes
from agent_wow_exit_recovery import finish_session
import agent_wow_session as session


def flight_column(surface, xyz):
    x,y,z = xyz
    terrain = surface.terrain.terrain_sample(x,y)
    if not terrain:
        raise RuntimeError('missing landing terrain')
    floor = terrain['ground_z']
    sm = surface.sample_batch([(x,y,floor)])[0]
    if (sm.source!='map' or sm.water_depth or sm.slope_deg>25 or abs(sm.z-floor)>.005
            or not -.005<=z-floor<3.5 or surface.line_of_sight([x,y,floor],[x,y,floor+5],
                eye_height=.05,target_height=0,use_cache=False) is not True):
        raise RuntimeError('landing column not clear')
    return floor


def check_corridor(surface, xyz, yaw):
    dx,dy = math.cos(yaw),math.sin(yaw)
    def point(a,b):
        return [xyz[0]+a*dx-b*dy,xyz[1]+a*dy+b*dx,xyz[2]+2.22]
    for y in (-.5,0,.5,1,1.5,2):
        for x in range(15):
            p=point(x*.25,y)
            if p[2]-flight_column(surface,p)<1.2:
                raise RuntimeError('flight path too close to ground')
        for height in (0,1,2):
            if surface.line_of_sight(point(0,y),point(3.5,y),eye_height=height,target_height=height,use_cache=False) is not True:
                raise RuntimeError('forward flight corridor blocked')
    for x in (2,2.5,3,3.5):
        for height in (0,1,2):
            if surface.line_of_sight(point(x,-.5),point(x,2),eye_height=height,target_height=height,use_cache=False) is not True:
                raise RuntimeError('strafe corridor blocked')


def physics_test(backend, test):
    from agent_wow_surface import movement_control_block_reason
    capture = Path('results/pure_network/asq_20261219_flight01.pkt')
    size = capture.stat().st_size
    def safe():
        st=backend.drain()
        me=st['self']
        target={}
        for e in st['event_log']:
            if str(e.get('guid'))=='10':
                target.update(e.get('fields') or {})
        if (str(me['guid'])!='10' or me['player_flags']!=8 or me['health']!=1793
                or st['login']['map']!=0 or me['in_combat'] is not False or me['ghost']
                or target.get('18',0) or target.get('19',0) or movement_control_block_reason(backend)
                or me['movement']['movement_flags']!=0):
            raise RuntimeError('Asq live safety check failed')
        xyz=backend.submitted_position[:3]
        proof=backend._root_support_proof(dict(mapId=0,sequence=backend.cursor,xyz=xyz))
        if not proof or proof.get('verticalClear'):
            raise RuntimeError('unconfirmed ground')
        return proof['floorZ']
    def phase(name, **extra):
        result=backend.rpc('bridge.asq_root_test', {'phase':name, **extra})
        if 'error' in result:
            raise RuntimeError('test phase rejected: '+name+' '+str(result['error'].get('message',''))[:120])
        if name in ('horizontal','descend','vertical','hover','revoke','fall-root','root-off','offshore','splash','walk-in','walk-out','ship-in','ship-out','knock-up','knock-push','knock-push-gen'):
            pos=result['result']['submittedPosition']
            if len(pos)!=4 or not all(map(math.isfinite,pos)):
                raise RuntimeError('invalid submitted position')
            backend.submitted_position=list(pos[:3])
            print(name,pos,flush=True)
        return result['result']
    safe()
    print('capture_offset',size,flush=True)
    try:
        phase('start')
        time.sleep(1)
        if capture.stat().st_size<=size:
            raise RuntimeError('no server capture activity')
        safe()
        boundary=backend.cursor
        if test in ('knock-up-test','knock-push-test','knock-se-test','knock-s-test','knock-n-test'):
            from asq_knock import knock_test
            knock_test(backend,phase,test)
            safe()
            return
        if test in ('ship-test','ship-return-test','zep-test','zep-return-test'):
            from asq_ship import ship_test
            ship_test(backend,phase,capture,size,reverse='-return-' in test,zeppelin=test.startswith('zep-'))
            return
        if test in ('lift-test','lift-walk-test','lift-up-test'):
            from asq_lift import lift_test
            lift_test(backend,phase,walk=test!='lift-test',up=test=='lift-up-test')
            safe()
            return
        if test=='water-test':
            from asq_water import water_test
            water_test(backend,phase)
            safe()
            return
        if test in ('permit-test','vertical-test','horizontal-test','revoke-test','hover-root-test','fall-root-test','root-off-test'):
            floor=safe()
            if test!='permit-test':
                xyz=backend.submitted_position[:3]
                speeds=backend.state['self']['movement'].get('speeds',[])
                if (len(speeds)<6 or speeds[5]!=7 or backend.surface_solver.surface.line_of_sight(
                        xyz,[*xyz[:2],floor+5],eye_height=.05,target_height=0,use_cache=False) is not True):
                    raise RuntimeError('flight speed or overhead clearance unavailable')
                if test=='horizontal-test':
                    check_corridor(backend.surface_solver.surface,xyz,backend.state['login']['position_xyzo'][3])
            phase('enable',floorZ=floor)
            time.sleep(.4)
            if test=='vertical-test':
                phase('vertical',floorZ=safe())
                time.sleep(.4)
            elif test=='horizontal-test':
                phase('horizontal',floorZ=safe())
                hover=backend.submitted_position
                floor=flight_column(backend.surface_solver.surface,hover)
                phase('descend',floorZ=floor,supportXy=hover[:2])
                time.sleep(.4)
            if test in ('revoke-test','hover-root-test','fall-root-test','root-off-test'):
                phase('hover',floorZ=safe())
                hover=backend.submitted_position
                if math.dist(xyz[:2],hover[:2])>.001 or not 1.9<hover[2]-floor<2.6:
                    raise RuntimeError('unexpected hover position')
                time.sleep(.6)
                if test in ('hover-root-test','root-off-test'):
                    phase('air-root',floorZ=flight_column(backend.surface_solver.surface,hover),supportXy=hover[:2])
                    deadline=time.monotonic()+15
                    while time.monotonic()<deadline:
                        state=backend.drain()
                        events=[e['kind'] for e in state['event_log'] if e['sequence']>boundary and
                                e['kind'] in ('force_root','force_unroot') and str(e.get('guid'))=='10']
                        if events==(['force_root'] if test=='root-off-test' else ['force_root','force_unroot']):
                            break
                        time.sleep(.1)
                    else:
                        raise RuntimeError('incomplete hover root cycle')
                    time.sleep(.6)
                state=backend.drain()
                expected_control='rooted' if test=='root-off-test' else None
                if movement_control_block_reason(backend)!=expected_control or backend.submitted_position!=hover or state['self']['in_combat'] is not False:
                    raise RuntimeError('hover control changed')
                action={'root-off-test':'root-off','fall-root-test':'fall-root'}.get(test,'revoke')
                phase(action,floorZ=flight_column(backend.surface_solver.surface,hover),supportXy=hover[:2])
                if action!='revoke':
                    deadline=time.monotonic()+12
                    while time.monotonic()<deadline:
                        state=backend.drain()
                        events=[e['kind'] for e in state['event_log'] if e['sequence']>boundary and
                                e['kind'] in ('force_root','force_unroot') and str(e.get('guid'))=='10']
                        if events==['force_root','force_unroot']:
                            break
                        time.sleep(.12)
                    else:
                        raise RuntimeError('root/unroot not observed')
            else:
                phase('disable',floorZ=safe())
            time.sleep(.5)
            safe()
            orders=[e['enabled'] for e in backend.state['event_log'] if e['sequence']>boundary
                    and e['kind']=='flight_permission' and str(e['guid'])=='10']
            if orders!=[True,False]:
                raise RuntimeError(f'incomplete permission sequence: {orders}')
            print('permission cycle observed',orders,flush=True)
            return
        if test!='root-test':
            raise ValueError('unknown probe')
        phase('root')
        deadline=time.monotonic()+15
        observed=[]
        while time.monotonic()<deadline:
            state=backend.drain()
            observed=[e['kind'] for e in state['event_log'] if e['sequence']>boundary and
                      e['kind'] in ('force_root','force_unroot') and str(e.get('guid'))=='10']
            if observed==['force_root','force_unroot']:
                time.sleep(.5)
                safe()
                print('root cycle observed',observed,flush=True)
                return
            time.sleep(.12)
        raise RuntimeError(f'root cycle incomplete: {observed}')
    finally:
        phase('end')
        time.sleep(.5)
        print('capture_end',capture.stat().st_size,flush=True)


def verify(folder):
    if list_active_game_processes():
        raise RuntimeError('owner present')
    payload = json.loads(input())
    db = payload['db']
    if (abs(time.time()-db['epoch']) > 15 or db['online'] != 0 or db['char_guid'] != '10'
            or db['flags'] not in (0, 2, 8, 10) or db['health'] <= 0):
        raise RuntimeError('Asq preflight blocked')
    config = json.loads((Path.home()/'wow-research/bridge-151077/config.yaml').read_text())
    candidate = payload.get('root_probe')
    if candidate:
        if not candidate.startswith('ack-contact-') or not candidate.replace('-','').isalnum():
            raise RuntimeError('invalid test build')
        src = Path('.cache') / candidate
        dest = folder/'modules/bridge'
        dest.mkdir(parents=True)
        for name in ('module','module.pb','module.yaml','compose.yaml','Dockerfile'):
            shutil.copy2(src/name,dest/name)
        (dest/'module').chmod(0o700)
        config['module_dir'] = str(dest.parent)
    (folder/'config').mkdir()
    (folder/'data').mkdir()
    config.update(config_dir=str(folder/'config'), data_dir=str(folder/'data'))
    cfg = folder/'config.yaml'
    cfg.write_text(json.dumps(config))
    auth = folder/'config/auth.json'
    auth.write_text(json.dumps({'username': 'observe', 'password': payload.pop('password')}))
    cli = str(Path.home()/'wow-research/agent-wow-cli-local18')
    os.environ.update(AGENT_WOW_CLI=cli, AGENT_WOW_LOCAL_REALM_ID='1',
                      AGENT_WOW_LOCAL_REALM_ADDRESS='127.0.0.1:8085')
    with session.Server(('127.0.0.1', 3724), session.Relay) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            result = subprocess.run([cli, '--config', str(cfg), 'auth', 'login'],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
            if result.returncode:
                raise RuntimeError('auth login failed; stop before character selection')
        finally:
            server.shutdown()
    if json.loads((folder/'config/realm.json').read_text())['id'] != 1:
        raise RuntimeError('wrong realm')
    session.folder = folder
    session.ensure_bridge_module = lambda: None
    session.MMAPS = '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'
    if payload.get('test') in ('lift-walk-test','lift-up-test','ship-test','ship-return-test','zep-test','zep-return-test','knock-up-test','knock-push-test','knock-se-test','knock-s-test','knock-n-test'):
        import agent_wow_surface
        agent_wow_surface.DEFAULT_VMAP_BIN=Path('.cache/vmap_lift_fix').resolve()
    run = 'observe_verify_' + str(time.time_ns())
    print(run, flush=True)
    backend = session.PureNetworkBackend(run, self_guid='10')
    report = {}
    try:
        backend.open()
        state = backend.drain()
        me = state['self']
        pos = state['login']['position_xyzo']
        print({k:me.get(k) for k in ('guid','level','health','in_combat','ghost','player_flags')},
              state['login'], len(state['errors']), flush=True)
        if str(me['guid'])!='10' or state['login']['map']!=db['map'] or math.dist(pos[:3],db['position'])>.1:
            raise RuntimeError('live character or position mismatch')
        print('support',backend.surface_solver.surface.sample_batch([tuple(pos[:3])])[0],flush=True)
        if candidate:
            physics_test(backend,payload['test'])
    finally:
        if backend.session:
            finish_session(backend,report=report,hold_ownership=True,finish_budget_seconds=0)
            print('ending',report['session_ending'].get('closed_after'),report['session_ending'].get('transport_closed'))
            if (report['session_ending'].get('closed_after') != 'logout' or
                    report['session_ending'].get('transport_closed') is not True):
                raise RuntimeError('normal logout not verified')


if __name__ == '__main__':
    os.umask(0o077)
    with WORKER_LOCK_PATH.open('a+') as worker, chain_lock_path(10).open('a+') as chain:
        for lock in (worker,chain):
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(dir='/dev/shm') as tmp:
            verify(Path(tmp))
