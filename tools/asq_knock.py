"""Asq only: measured westward knockback and vertical knockup corridor."""
import math
import time
from asq_lift import require

ORIGIN=(-9083.849609375,-182.02799988,74.340909)
WOLF=(-9079.849609375,-182.02799988,74.640503)

DIRECTION_TESTS={
    'knock-se-test': ('knock-stage-se', (-9076.3855,-184.028,74.732), (math.cos(math.radians(330)), math.sin(math.radians(330))), 30.0, False),
    'knock-s-test':  ('knock-stage-s',  (-9079.8496,-186.028,74.272), (0.0, -1.0), 32.0, True),
    'knock-n-test':  ('knock-stage-n',  (-9079.8496,-178.028,74.526), (0.0,  1.0), 58.0, False),
}


def corridor_dir(surface,pos,origin,ux,uy,max_slope=30.0,allow_shallow_water=False):
    require(surface.map_id==0 and math.dist(pos,origin)<.006,'unreviewed origin')
    x,y,z=pos
    refs=[(x+ux*i*.05,y+uy*i*.05,surface.terrain.terrain_sample(x+ux*i*.05,y+uy*i*.05)['ground_z']) for i in range(282)]
    hits=surface.sample_batch(refs)
    require(len(hits)==282 and all(h.source=='map' and h.slope_deg<max_slope and h.vmap_z is None and
            (allow_shallow_water or h.water_depth==0) for h in hits),'no clear ground')
    require(abs(hits[0].z-z)<.005,'launch support')
    px,py=-uy,ux
    for offset in (-.5,0,.5):
        for level in (.5,1.5,2.5,3.5,4.5):
            require(surface.line_of_sight((x+px*offset,y+py*offset,z),(refs[-1][0]+px*offset,refs[-1][1]+py*offset,z),
                    eye_height=level,target_height=level,use_cache=False) is True,'obstruction')
    require(surface.line_of_sight(pos,WOLF,eye_height=1.4,target_height=1,use_cache=False) is True,'caster LoS')
    return [h.z for h in hits]


def corridor(surface,pos):
    require(surface.map_id==0 and math.dist(pos,ORIGIN)<.002,'unreviewed origin')
    x,y,z=pos
    refs=[(x-i*.05,y,surface.terrain.terrain_sample(x-i*.05,y)['ground_z']) for i in range(282)]
    hits=surface.sample_batch(refs)
    # Beyond 13.3 yd the buffer steepens to 25.2 degrees; contact must
    # still occur inside the flatter first 13 yd of this measured corridor.
    require(len(hits)==282 and all(h.source=='map' and h.slope_deg<30 and h.water_depth==0 and
            h.vmap_z is None for h in hits),'no clear ground')
    require(all(h.slope_deg<23 for h in hits[:261]),'steep contact')
    require(abs(hits[0].z-z)<.003,'launch support')
    for offset in (-.5,0,.5):
        for level in (.5,1.5,2.5,3.5,4.5):
            require(surface.line_of_sight((x,y+offset,z),(refs[-1][0],y+offset,z),eye_height=level,
                    target_height=level,use_cache=False) is True,'obstruction')
    require(surface.line_of_sight(pos,WOLF,eye_height=1.4,target_height=1,use_cache=False) is True,'caster LoS')
    return [h.z for h in hits]


def knock_test(backend,phase,test):
    def check():
        st=backend.drain();me=st['self']
        require(str(me['guid'])=='10' and me['player_flags']==8 and me['health']==1793 and
                me['in_combat'] is False and not me.get('ghost') and backend.current_map_id==0 and
                not backend.on_transport and not backend.transfer_pending,'unsafe character')
        return st
    def caster(st):
        wolves=[]
        for obj in st['visible_objects']:
            if obj.get('type_id')==4 and str(obj['guid'])!='10':raise RuntimeError('another player nearby')
            if obj.get('type_id')!=3 or obj.get('entry')!=69:continue
            mv=obj.get('movement') or {}
            if (obj.get('health',0)>0 and not obj.get('in_combat') and mv.get('movement_flags')==0
                    and math.dist(mv['position_xyzo'][:3],WOLF)<.005):wolves.append(str(obj['guid']))
        require(len(wolves)==1,'stationary wolf not found')
        return wolves[0]
    gen_spec=DIRECTION_TESTS.get(test)
    if gen_spec is not None:
        stage_phase,exp_origin,(ux,uy),max_slope,allow_shallow=gen_spec
        corridor_dir(backend.surface_solver.surface,exp_origin,exp_origin,ux,uy,max_slope,allow_shallow)
        phase(stage_phase)
    else:
        corridor(backend.surface_solver.surface,ORIGIN)
        phase('knock-stage')
    try:
        time.sleep(3);st=check();guid=caster(st)
        if gen_spec is not None:
            stage_phase,exp_origin,(ux,uy),max_slope,allow_shallow=gen_spec
            heights=corridor_dir(backend.surface_solver.surface,backend.submitted_position[:3],exp_origin,ux,uy,max_slope,allow_shallow)
            rpc_phase='knock-push-gen'
        else:
            heights=corridor(backend.surface_solver.surface,backend.submitted_position[:3])
            rpc_phase=test.removesuffix('-test')
        boundary=backend.cursor
        phase('knock-select',liftGuid=guid)
        time.sleep(.8);st=check()
        selected={}
        for e in st['event_log']:
            if e['sequence']>boundary and str(e.get('guid'))=='10':selected.update(e.get('fields') or {})
        require((selected.get('18',0) | (selected.get('19',0)<<32))==int(guid)==int(caster(st)),'selection mismatch')
        response=phase(rpc_phase,heights=heights)
        time.sleep(1);st=check()
        orders=[e for e in st['event_log'] if e['sequence']>boundary and e['kind']=='knockback' and e['guid']=='10']
        require(len(orders)==1,'missing knock order')
        end=backend.submitted_position[:3]
        hit=backend.surface_solver.surface.sample_batch([tuple(end)])[0]
        require(hit.source=='map' and abs(hit.z-end[2])<.005,'contact mismatch')
        phase('lift-gps');time.sleep(.6)
        print('verified',orders[0],response['elapsedMs'],hit.z,flush=True)
    finally:
        time.sleep(1);st=backend.drain()
        require(st['self']['in_combat'] is False and st['self']['player_flags']==8,'not safe to leave')
        phase('home');time.sleep(3);check()
        require(math.dist(backend.submitted_position[:3],[1125.436157,-1761.194702,62.1594])<.005,'home mismatch')
