"""Menu-priced weapon or empty bag-slot purchases, one confirmed unit at a time."""
import argparse
import base64
import json
import math
import struct
from pathlib import Path
from agent_wow_session import PureNetworkBackend
from agent_wow_exit_recovery import finish_session
from upgrade_axe_once import vendor_list, safe, wait, bag_item
from sell_gray_once import money


def equipped_guid(state, slot):
    fields={}
    for e in state['event_log']:
        if e.get('guid')=='9':fields.update(e.get('fields',{}))
    return str(fields.get(str(324+2*slot),0)|(fields.get(str(325+2*slot),0)<<32))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--run-id',required=True)
    p.add_argument('--vendor-entry',required=True,type=int)
    p.add_argument('--item',required=True,type=int,choices=(2491,4496))
    p.add_argument('--slots',required=True,nargs='+',type=int)
    a=p.parse_args()
    if (a.item==2491 and a.slots!=[15]) or (a.item==4496 and any(s not in (20,21,22) for s in a.slots)):
        p.error('only audited weapon or empty bag slots supported')
    path=Path(__file__).resolve().parents[1]/f'results/pure_network/buy_supplies_{a.run_id}.json'
    if path.exists():raise SystemExit('report exists; reconcile')
    b=PureNetworkBackend(a.run_id);report={'run_id':a.run_id,'status':'unknown','purchases':[]}
    def save(_=None):
        tmp=path.with_suffix('.json.tmp');tmp.write_text(json.dumps(report,indent=2),encoding='utf-8');tmp.replace(path)
    try:
        b.open();state=safe(b)
        here=(b.submitted_position or b.observed_position)[:3]
        vendors=[o for o in state['visible_objects'] if o.get('entry')==a.vendor_entry
                 and math.dist(here,o['movement']['position_xyzo'][:3])<=5]
        if len(vendors)!=1:raise RuntimeError('vendor not uniquely in range')
        guid=vendors[0]['guid'];baseline=b.cursor
        b.rpc('bridge.vendor_inventory',{'guid':guid})
        state=wait(b,lambda s:any(e.get('opcode')==0x19f and e['sequence']>baseline for e in s['event_log']))
        raw=next(e for e in reversed(state['event_log']) if e.get('opcode')==0x19f and e['sequence']>baseline)
        identity,rows=vendor_list(base64.b64decode(raw['payload_base64']))
        if identity!=guid:raise RuntimeError('menu identity mismatch')
        offer=next((r for r in rows if r['item']==a.item and r['buy_count']==1 and r['extended']==0),None)
        if not offer or offer['price']>{2491:484,4496:500}[a.item]:raise RuntimeError('audited offer missing/price changed')
        report['offer']=offer
        for slot in a.slots:
            state=safe(b)
            if a.item==4496 and equipped_guid(state,slot)!='0':raise RuntimeError('bag slot occupied')
            before=money(state)
            if before-offer['price']<300:raise RuntimeError('repair reserve insufficient')
            prior={o['guid'] for o in bag_item(state,a.item)}
            row={'item':a.item,'equip_slot':slot,'money_before':before,'dispatched':True}
            report['purchases'].append(row);baseline=b.cursor;save()
            row['reply']=b.rpc('bridge.buy_item',{'vendorGuid':guid,'item':a.item,'vendorSlot':offer['slot'],'count':1})
            def confirmed(s):
                packet=False
                for e in s['event_log']:
                    if e.get('opcode')==0x1a4 and e['sequence']>baseline:
                        data=base64.b64decode(e['payload_base64'])
                        if len(data)==20:
                            vg,vs,stock,count=struct.unpack('<QIiI',data)
                            packet=packet or (str(vg)==guid and vs==offer['slot'] and count==1)
                return packet and money(s)==before-offer['price'] and any(o['guid'] not in prior for o in bag_item(s,a.item))
            state=wait(b,confirmed)
            item=next(o for o in bag_item(state,a.item) if o['guid'] not in prior)
            row.update(buy_confirmed=True,item_guid=item['guid'],money_after=money(state));save()
            row['equip_dispatched']=True;save()
            row['equip_reply']=b.rpc('bridge.equip_item',{'itemGuid':item['guid'],'slot':slot})
            wait(b,lambda s:equipped_guid(s,slot)==item['guid'])
            row['equip_confirmed']=True;save()
        report['status']='purchases_equipped_verified'
    except Exception as exc:report['error']=f'{type(exc).__name__}: {exc}'
    finally:finish_session(b,report=report,hold_ownership=True,finish_budget_seconds=0,checkpoint=save);save()


if __name__=='__main__':main()
