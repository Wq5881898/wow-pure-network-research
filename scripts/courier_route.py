"""Execute ordered travel/accept/turn-in content with server readback.

Content/phase split follows the archived PR18 quest runtime; reuse existing
bounded movement and guarded ending. Mutations are journaled before sending.
Unknown replies never cause automatic accept/reward redispatch.
"""
import argparse
import base64
import json
import math
import os
import struct
import time
from pathlib import Path
import agent_wow_session as session
from agent_wow_session import PureNetworkBackend
from agent_wow_exit_recovery import finish_session
from agent_wow_travel import travel
from agent_wow_surface import create_default_motion_solver
from efficiency_session import resume_ready, player_progress
from route_metrics import RouteMetrics
from agent_wow_attackers import active_attackers

ROOT = Path(__file__).resolve().parents[1]


def quest_in(state, quest):
    return next((q for q in state.get('self', {}).get('quest_log', []) if q['quest']==quest), None)


def log_entries(backend):
    return backend.observe().quest_log


def wait_for(backend, predicate, seconds=8):
    deadline = time.monotonic()+seconds
    while time.monotonic()<deadline:
        state = backend.drain()
        if predicate(state):
            return state
        time.sleep(.2)
    raise RuntimeError('server postcondition unconfirmed; reconcile, do not redispatch')


def matched_reward(state, baseline, quest):
    for event in state.get('event_log', []):
        if event.get('sequence',0)<=baseline or event.get('opcode')!=0x191:
            continue
        raw=base64.b64decode(event['payload_base64'])
        if len(raw)>=4 and struct.unpack_from('<I',raw)[0]==quest:
            return True
    return False


def nearby_giver(backend, entry):
    state=backend.drain()
    here=(backend.submitted_position or backend.observed_position)[:3]
    candidates=[o for o in state['visible_objects'] if o.get('entry')==entry
                and math.dist(here,o['movement']['position_xyzo'][:3])<=5]
    if len(candidates)!=1:
        raise RuntimeError('quest giver not uniquely in interaction range')
    return candidates[0]['guid']


def courier_defender(backend, state):
    me=state['self']
    attackers=active_attackers(state,backend.self_guid)
    if (len(attackers)!=1 or me.get('ghost') or not me.get('max_health')
            or me.get('health',0)<me['max_health']*.7):
        return False
    target=attackers[0]
    if target.get('entry') not in (3125,3099) or not 5<=target.get('level',0)<=7:
        return False
    backend.target=target
    return True


def courier_travel(backend, step, record, report, save, *, attempts=6):
    corridor=json.loads((ROOT/step['corridor']).read_text(encoding='utf-8'))['path']
    step_radius=float(step.get('radius',28.0))
    step_batch=float(step.get('batch_distance',24.0))
    for _ in range(attempts):
        part={}
        record.setdefault('travel_attempts',[]).append(part)
        travel(backend,report=part,goal=step['goal'],legs=100,radius=step_radius,stop_distance=3,
               validated_corridor=corridor,batch_distance=step_batch,
               combat_handoff=lambda state:courier_defender(backend,state))
        record['travel']=part.get('travel',{})
        save()
        if record['travel'].get('reached_goal_area'):
            return
        if not part.get('combat_handoff'):
            raise RuntimeError('courier route incomplete; reconcile actual landing')
        state=backend.drain()
        if not courier_defender(backend,state):
            raise RuntimeError('defensive handoff changed; recovery required')
        target=dict(backend.target)
        result=backend._do_fight({'budget':45,'engage_timeout':1,'attack_attempts':1},75)
        record.setdefault('defensive_fights',[]).append({'guid':target['guid'],
            'entry':target['entry'],'level':target['level'],'result':result})
        save()
        resume_ready(backend,report,save,'courier defensive encounter')
    raise RuntimeError('courier encounter budget reached; reconcile route')


def free_backpack_slots(state, self_guid):
    """Return free base backpack slots (0..16), or None if inventory fields are absent."""
    from agent_wow_town_service import carried_item_slots, _rebuild_live_fields
    fields = _rebuild_live_fields(state).get(str(self_guid))
    if not fields:
        return None
    if not any(int(k) in range(384, 416) for k in fields if str(k).isdigit()):
        return None
    carried = carried_item_slots(state, self_guid=str(self_guid))
    used_bp = sum(1 for item in carried if item.get('bag_slot') == 'backpack')
    return max(0, 16 - used_bp)


def quest_step(backend, step, record, save):
    quest=step['quest']
    active=any(q['quest']==quest for q in log_entries(backend))
    if step['kind']=='accept' and active:
        record['status']='already_active'
        return
    if step['kind']=='turn_in' and not active:
        raise RuntimeError('quest absent before turn-in; must reconcile rewarded state')
    guid=nearby_giver(backend,step['npc_entry'])
    record['npc_guid']=guid
    if step['kind']=='turn_in':
        need_slots = int(step.get('require_free_slots', 1))
        cur_state = getattr(backend, 'state', None)
        if need_slots > 0 and isinstance(cur_state, dict):
            free_slots = free_backpack_slots(cur_state, getattr(backend, 'self_guid', '9'))
            if free_slots is not None:
                record['free_backpack_slots'] = free_slots
                if free_slots < need_slots:
                    raise RuntimeError(f'insufficient_bag_slots_before_turn_in: free={free_slots}<{need_slots}')
    if step['kind']=='accept':
        baseline=backend.cursor
        backend.rpc('bridge.query_quest',{'guid':guid,'quest':quest})
        wait_for(backend,lambda state:any(e.get('sequence',0)>baseline and e.get('opcode')==0x188
                 and (e.get('quest') or {}).get('quest')==quest for e in state['event_log']))
        record['accept_dispatched']=True
        save()
        record['reply']=backend.rpc('bridge.accept_quest',{'guid':guid,'quest':quest})
        wait_for(backend,lambda _:any(q['quest']==quest for q in log_entries(backend)))
        if step.get('expected_item'):
            totals=backend.observe().item_totals
            if int(totals.get(str(step['expected_item']),0))<1:
                raise RuntimeError('source quest item unconfirmed')
        record['status']='active_confirmed'
    else:
        baseline=backend.cursor
        record['complete_dispatched']=True
        save()
        record['complete_reply']=backend.rpc('bridge.complete_quest',{'guid':guid,'quest':quest})
        deadline=time.monotonic()+8
        offer=False
        requested=False
        while time.monotonic()<deadline:
            state=backend.drain()
            if matched_reward(state,baseline,quest):
                break
            # Offer payload starts with uint64 NPC + uint32 quest.
            for event in state['event_log']:
                if (not requested and event.get('sequence',0)>baseline
                        and event.get('opcode')==0x18b):
                    raw=base64.b64decode(event['payload_base64'])
                    if len(raw)>=12 and struct.unpack_from('<QI',raw)==(int(guid),quest):
                        record['request_reward_dispatched']=True
                        save()
                        record['request_reward_reply']=backend.rpc('bridge.request_reward',{'guid':guid,'quest':quest})
                        requested=True
                if event.get('sequence',0)>baseline and event.get('opcode')==0x18d:
                    raw=base64.b64decode(event['payload_base64'])
                    if len(raw)>=12 and struct.unpack_from('<QI',raw)==(int(guid),quest):
                        offer=True
            if offer:
                record['reward_dispatched']=True
                save()
                record['reward_reply']=backend.rpc('bridge.reward_quest',{'guid':guid,'quest':quest})
                state=wait_for(backend,lambda s:matched_reward(s,baseline,quest))
                break
            time.sleep(.2)
        else:
            raise RuntimeError('no matching completion/offer; no reward guessed')
        if not matched_reward(state,baseline,quest):
            raise RuntimeError('matching reward packet missing')
        if any(q['quest']==quest for q in log_entries(backend)):
            raise RuntimeError('reward seen but quest remains in log')
        record['status']='reward_confirmed'


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id',required=True)
    parser.add_argument('--plan',type=Path,required=True)
    parser.add_argument('--start-step',type=int,default=0)
    parser.add_argument('--char-guid',default='9')
    args=parser.parse_args()
    path=ROOT/f'results/pure_network/courier_{args.run_id}.json'
    if path.exists():raise SystemExit('existing run; reconcile first')
    plan=json.loads(args.plan.read_text(encoding='utf-8'))
    if plan.get('version')!=1 or plan.get('map')!=1:raise SystemExit('unsupported content')
    bridge_dir=os.environ.get('AGENT_WOW_BRIDGE_DIR')
    if bridge_dir:
        session.folder=Path(bridge_dir)
        session.ensure_bridge_module=lambda:None
    default_cli='/home/wowlab/wow-research/agent-wow-cli-local18'
    if not os.environ.get('AGENT_WOW_CLI') and Path(default_cli).is_file():
        os.environ['AGENT_WOW_CLI']=default_cli
    report={'run_id':args.run_id,'plan':str(args.plan),'char_guid':str(args.char_guid),'status':'preparing','steps':[]}
    metrics=RouteMetrics()
    backend=PureNetworkBackend(args.run_id,self_guid=str(args.char_guid))
    backend.surface_solver=create_default_motion_solver(int(plan.get('map',1)),mmaps_dir=session.MMAPS)
    backend.escape_safe_anchors=plan.get('escape_safe_anchors') or [[-581.734,-4109.51,43.67351]]
    def save(_=None):
        temp=path.with_suffix('.json.tmp')
        temp.write_text(json.dumps(report,indent=2),encoding='utf-8')
        temp.replace(path)
    original=backend.drain
    def drain(*a,**kw):
        state=original(*a,**kw)
        if state.get('self'):
            report['current']=player_progress(state)
            report['metrics']=metrics.observe(report['current'])
            report['last_observed_at']=time.time()
            save()
        return state
    backend.drain=drain
    try:
        backend.open()
        backend.incremental.max_packets=100000
        report['initial']=player_progress(backend.drain())
        for index,step in enumerate(plan['steps'][args.start_step:],args.start_step):
            resume_ready(backend,report,save,'courier step readiness')
            record={'index':index,'content':step,'status':'started','started_at':time.time()}
            report['steps'].append(record)
            report['status']='running'
            save()
            if step['kind']=='travel':
                courier_travel(backend,step,record,report,save)
                record['status']='arrived'
            elif step['kind'] in ('accept','turn_in'):
                quest_step(backend,step,record,save)
            else:raise ValueError('unsupported step')
            record['finished_at']=time.time()
            save()
        report['status']='content_complete'
    except KeyboardInterrupt:
        report['status']='operator_requested_safe_stop'
    except Exception as exc:
        report.update(status='requires_reconciliation',error=f'{type(exc).__name__}: {exc}')
    finally:
        try:
            if getattr(backend,'surface_solver',None) is not None:
                backend.surface_solver.surface.close()
        except Exception:
            pass
        finish_session(backend,report=report,hold_ownership=True,finish_budget_seconds=0,checkpoint=save)
        report['finished_at']=time.time()
        save()
    if report.get('status')!='content_complete':
        raise SystemExit(1)


if __name__=='__main__':main()
