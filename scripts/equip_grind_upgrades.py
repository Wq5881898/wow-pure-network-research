"""Equip explicitly reviewed gloves and a bag; verify inventory GUID slots."""
import json
import sys
import time
from pathlib import Path
from agent_wow_session import PureNetworkBackend
from agent_wow_exit_recovery import finish_session
from sell_gray_once import backpack_guids


def inventory_slots(state):
    fields={}
    for event in state['event_log']:
        if event.get('guid')=='9':fields.update(event.get('fields',{}))
    return {slot:str(fields.get(str(324+slot*2),0)|(fields.get(str(325+slot*2),0)<<32))
            for slot in (9,19)}


def main():
    run=sys.argv[1]
    path=Path(__file__).resolve().parents[1]/f'results/pure_network/equip_grind_{run}.json'
    if path.exists():raise SystemExit('report exists')
    backend=PureNetworkBackend(run)
    report={'run_id':run,'status':'unknown','equips':[]}
    def save(_=None):
        temp=path.with_suffix('.json.tmp');temp.write_text(json.dumps(report,indent=2),encoding='utf-8');temp.replace(path)
    try:
        backend.open()
        for entry,slot in ((2653,9),(5572,19),(3287,6),(2643,8),(4562,15)):
            state=backend.drain();me=state['self']
            if me['ghost'] or me['health']<=0 or me['in_combat'] is not False:
                raise RuntimeError('unsafe equipment state')
            candidates=[o for o in state['visible_objects'] if o.get('entry')==entry
                        and o.get('owner_guid')=='9' and o['guid'] in backpack_guids(state)]
            if len(candidates)!=1:raise RuntimeError('upgrade not unique in main backpack')
            if slot==19 and inventory_slots(state)[19]!='0':
                raise RuntimeError('bag slot already occupied; do not replace')
            row={'entry':entry,'slot':slot,'guid':candidates[0]['guid'],'dispatched':True}
            report['equips'].append(row);save()
            row['reply']=backend.rpc('bridge.equip_item',{'itemGuid':row['guid'],'slot':slot})
            deadline=time.monotonic()+8
            while time.monotonic()<deadline:
                state=backend.drain()
                if inventory_slots(state)[slot]==row['guid']:
                    row['confirmed']=True;break
                time.sleep(.2)
            else:raise RuntimeError('equip unconfirmed; no retry')
            save()
        report['status']='upgrades_verified'
    except Exception as exc:report['error']=f'{type(exc).__name__}: {exc}'
    finally:
        finish_session(backend,report=report,hold_ownership=True,finish_budget_seconds=0,checkpoint=save);save()


if __name__=='__main__':main()
