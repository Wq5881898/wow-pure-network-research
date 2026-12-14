"""Explicit reviewed loot sales then one menu-priced axe purchase and equip."""
import argparse
import base64
import json
import math
import struct
import time
from pathlib import Path
from agent_wow_session import PureNetworkBackend
from agent_wow_exit_recovery import finish_session
from sell_gray_once import money, backpack_guids
from repair_equipped_once import snapshot

SALES={769:(2,3),5466:(4,8),4867:(2,8)}


def vendor_list(raw):
    if len(raw)<9:raise ValueError('truncated vendor list')
    guid,count=struct.unpack_from('<QB',raw)
    if count>150 or len(raw)!=9+32*count:raise ValueError('vendor row length mismatch')
    rows=[]
    for index in range(count):
        slot,item,display,stock,price,durability,buy_count,extended=struct.unpack_from('<IIIiIIII',raw,9+32*index)
        rows.append({'slot':slot,'item':item,'stock':stock,'price':price,'buy_count':buy_count,'extended':extended})
    return str(guid),rows


def safe(backend):
    state=backend.drain()
    me=state['self']
    if me['ghost'] or me['health']<=0 or me['in_combat'] is not False:
        raise RuntimeError('unsafe equipment transaction')
    return state


def wait(backend,predicate):
    deadline=time.monotonic()+8
    while time.monotonic()<deadline:
        state=safe(backend)
        if predicate(state):return state
        time.sleep(.2)
    raise RuntimeError('transaction unconfirmed; do not resend')


def bag_item(state,entry):
    return [o for o in state['visible_objects'] if o.get('entry')==entry
            and o.get('owner_guid')=='9' and o['guid'] in backpack_guids(state)]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id',required=True)
    args=parser.parse_args()
    path=Path(__file__).resolve().parents[1]/f'results/pure_network/axe_upgrade_{args.run_id}.json'
    if path.exists():raise SystemExit('report exists')
    backend=PureNetworkBackend(args.run_id)
    report={'run_id':args.run_id,'status':'unknown','sales':[]}
    def save(_=None):
        temp=path.with_suffix('.json.tmp');temp.write_text(json.dumps(report,indent=2),encoding='utf-8');temp.replace(path)
    try:
        backend.open();state=safe(backend)
        report['before']=snapshot(state)
        here=(backend.submitted_position or backend.observed_position)[:3]
        vendors=[o for o in state['visible_objects'] if o.get('entry')==3159
                 and math.dist(here,o['movement']['position_xyzo'][:3])<=5]
        if len(vendors)!=1:raise RuntimeError('Kzan not uniquely in range')
        guid=vendors[0]['guid'];report['vendor_guid']=guid
        baseline=backend.cursor
        backend.rpc('bridge.vendor_inventory',{'guid':guid})
        state=wait(backend,lambda s:any(e.get('opcode')==0x19f and e['sequence']>baseline for e in s['event_log']))
        event=next(e for e in reversed(state['event_log']) if e.get('opcode')==0x19f and e['sequence']>baseline)
        identity,rows=vendor_list(base64.b64decode(event['payload_base64']))
        if identity!=guid:raise RuntimeError('vendor identity mismatch')
        row=next((r for r in rows if r['item']==2479 and r['buy_count']==1 and r['extended']==0),None)
        if not row:raise RuntimeError('no normal Broad Axe offer')
        report['offer']=row
        if row['price']>108:raise RuntimeError('unexpected axe price')
        for entry,(count,price) in SALES.items():
            state=safe(backend);items=bag_item(state,entry)
            if len(items)!=1 or items[0].get('stack_count')!=count:
                raise RuntimeError('sale stack differs from explicit audited quantity')
            item=items[0];before=money(state)
            sale={'entry':entry,'guid':item['guid'],'count':count,'money_before':before,'dispatched':True}
            report['sales'].append(sale);save()
            sale['reply']=backend.rpc('bridge.sell_item',{'vendorGuid':guid,'itemGuid':item['guid'],'count':count})
            state=wait(backend,lambda s:not bag_item(s,entry) and money(s)==before+count*price)
            sale.update(confirmed=True,money_after=money(state));save()
        state=safe(backend);before=money(state)
        if before<row['price'] or bag_item(state,2479):raise RuntimeError('buy budget/ownership mismatch')
        baseline=backend.cursor
        report['buy']={'dispatched':True,'money_before':before};save()
        report['buy']['reply']=backend.rpc('bridge.buy_item',{'vendorGuid':guid,'item':2479,'vendorSlot':row['slot'],'count':1})
        def bought(state):
            matching=False
            for event in state['event_log']:
                if event.get('opcode')==0x1a4 and event['sequence']>baseline:
                    raw=base64.b64decode(event['payload_base64'])
                    if len(raw)==20:
                        vendor,slot,stock,count=struct.unpack('<QIiI',raw)
                        matching=matching or (str(vendor)==guid and slot==row['slot'] and count==1)
            return matching and len(bag_item(state,2479))==1 and money(state)==before-row['price']
        state=wait(backend,bought)
        report['buy'].update(confirmed=True,money_after=money(state));save()
        for entry,slot in ((2479,15),(4665,14)):
            items=bag_item(safe(backend),entry)
            if len(items)!=1:raise RuntimeError('equip item not unique')
            intent={'entry':entry,'guid':items[0]['guid'],'slot':slot,'dispatched':True}
            report.setdefault('equips',[]).append(intent);save()
            intent['reply']=backend.rpc('bridge.equip_item',{'itemGuid':intent['guid'],'slot':slot})
            wait(backend,lambda s:any(i['entry']==entry and i['slot']==slot for i in snapshot(s)['equipped']))
            intent['confirmed']=True;save()
        report.update(status='upgrade_verified',after=snapshot(safe(backend)))
    except Exception as exc:report['error']=f'{type(exc).__name__}: {exc}'
    finally:
        finish_session(backend,report=report,hold_ownership=True,finish_budget_seconds=0,checkpoint=save);save()


if __name__=='__main__':main()
