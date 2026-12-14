"""Derived timing details, replay <=500 packets per apply; no live connection."""
import json,sys
from pathlib import Path
from collections import defaultdict,Counter
sys.path.insert(0,str(Path(__file__).resolve().parent))
from agent_wow_worldstate import IncrementalWorld
F=Path(__file__).resolve().parents[1]/'results/pure_network'
out={}
for suffix in ('m6','m7'):
    run='level13_boar_20261114_'+suffix
    d=json.loads((F/f'efficiency_{run}.json').read_text());cap=json.loads((F/f'agent_wow_bridge_{run}.packets.json').read_text())
    w=IncrementalWorld(cap['session_id'],cap['self_guid']);w.max_packets=1000000
    for i in range(0,len(cap['packets']),500):s=w.apply(cap['packets'][i:i+500])
    times={p['sequence']:p['monotonic_ms'] for p in cap['packets']}
    hp=[(e['sequence'],e['fields']['24']) for e in s['event_log'] if e.get('guid')=='9' and '24' in e.get('fields',{})]
    deaths={}
    for e in s['event_log']:
        if e.get('guid')!='9' and e.get('fields',{}).get('24')==0:deaths.setdefault(e['guid'],e['sequence'])
    rec=defaultdict(list);wins=defaultdict(lambda:Counter())
    for a in d['actions']:
        seq=deaths.get(a.get('guid'))
        if not seq or a.get('outcome')!='target_dead':continue
        t=times[seq];win=int(max(0,t-d['timings']['setup']*1000)//1800000)
        wins[win].update(kills=1,xp=(a['after']['xp']-a['before']['xp']) if a['after']['level']==a['before']['level'] else 0,fight_seconds=a['seconds'])
        if a['after']['in_combat'] is False:
            nxt=next(((q,h) for q,h in hp if q>=seq and h>=a['after']['max_health']),None)
            if a['after']['health']>=a['after']['max_health']:dt=0
            elif nxt:dt=(times[nxt[0]]-t)/1000
            else:continue
            if 0<=dt<=120:rec[f"{a['entry']}:{a['level']}"].append(dt)
    out[suffix]={'recovery_definition':'packet time from target health0 to first transmitted full player HP; excludes samples >120s; may include movement, not pure regen/sleep',
      'full_hp_delays':{k:{'n':len(v),'mean_seconds':sum(v)/len(v),'max_seconds':max(v)} for k,v in rec.items()},
      'half_hour_kills':{k:dict(v) for k,v in wins.items()}}
p=F/'level14_time_details_20261115.json'
if p.exists():raise SystemExit('analysis exists')
p.write_text(json.dumps(out,indent=2));print(json.dumps(out,indent=2))
