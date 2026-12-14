"""Read-only m6/m7 evidence analysis. No game session is opened."""
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from agent_wow_worldstate import IncrementalWorld

ROOT=Path(__file__).resolve().parents[1]
F=ROOT/'results/pure_network'

def analyze(run):
    d=json.loads((F/f'efficiency_{run}.json').read_text())
    groups=defaultdict(list)
    for a in d.get('actions',[]):
        if a.get('outcome')=='target_dead':
            groups[f"{a.get('entry')}:{a.get('level')}"].append(a)
    stats={}
    for k,rows in groups.items():
        xp=[a['after']['xp']-a['before']['xp'] for a in rows if a['after']['level']==a['before']['level']]
        secs=[a.get('seconds',0) for a in rows]
        stats[k]={'kills':len(rows),'same_level_xp_samples':len(xp),'mean_xp':sum(xp)/len(xp) if xp else None,
                  'mean_fight_seconds':sum(secs)/len(secs),'mean_hp_loss':sum(a['before']['health']-a['after']['health'] for a in rows)/len(rows)}
    cap=json.loads((F/f'agent_wow_bridge_{run}.packets.json').read_text())
    world=IncrementalWorld(cap['session_id'],cap['self_guid']);world.max_packets=1000000
    objects={}; events=[]; seen=set(); health=[]
    for i in range(0,len(cap['packets']),500):
        s=world.apply(cap['packets'][i:i+500])
        objects.update({o['guid']:o for o in s.get('visible_objects',[])})
        for e in s['event_log']:
            key=(e.get('sequence'),e.get('kind'),str(e.get('fields',{})))
            if key in seen:continue
            seen.add(key)
            if e.get('kind') in ('attacker_state','attack_start','attack_stop'): events.append(e)
            if e.get('guid')=='9' and '24' in e.get('fields',{}):health.append({'sequence':e['sequence'],'hp':e['fields']['24']})
    lastseq=cap['packets'][-1]['sequence']; cutoff=lastseq-500
    endevents=[e for e in events if e['sequence']>=cutoff]
    ids=set()
    for e in endevents:
        a=e.get('attack',{})
        ids.update(str(a[k]) for k in ('attacker_guid','target_guid') if a.get(k) and str(a[k])!='9')
    times={p['sequence']:p.get('monotonic_ms') for p in cap['packets']}
    for e in endevents:e['packet_ms']=times.get(e['sequence'])
    activity=F/f'activity_{run}.jsonl'
    phases=defaultdict(lambda:Counter(count=0,seconds=0))
    windows=defaultdict(lambda:defaultdict(lambda:Counter(count=0,seconds=0)))
    start=d.get('started_at',d['preparation_started_at'])
    if activity.exists():
        with activity.open() as h:
            for line in h:
                r=json.loads(line)
                if r.get('event')!='end':continue
                phase=r.get('phase'); outcome=r.get('outcome'); sec=r.get('elapsed_seconds',0)
                key=f'{phase}:{outcome}';phases[key].update(count=1,seconds=sec)
                win=max(0,int((r.get('started_at',start)-start)//1800))
                windows[win][key].update(count=1,seconds=sec)
    return {'run':run,'summary':{k:d.get(k) for k in ('status','error','kills','initial','timed_initial','final_before_logout','current','experiment_elapsed','total_seconds','timings')},
      'outcomes':dict(Counter(a.get('outcome') for a in d.get('actions',[]))), 'entry_level_stats':stats,
      'recovery_summaries':[{'reason':r.get('reason'),'resumed':r.get('resumed'),'duration':r.get('finished_at',0)-r.get('started_at',0),
        'attempts':[{k:v for k,v in a.items() if k not in ('samples','observations','points','final','retreat','fallback')} for a in r.get('attempts',[])]} for r in d.get('recoveries',[])],
      'last_actions':d.get('actions',[])[-3:], 'last_patrol':{k:v for k,v in (d.get('patrol_moves') or [{}])[-1].items() if k!='travel_return_plan'},
      'last_return_plan':{k:v for k,v in (d.get('patrol_moves') or [{}])[-1].get('travel_return_plan',{}).items() if k!='points'},
      'decode':{'batch_size':500,'packets':len(cap['packets']),'capture_complete':cap.get('capture_complete'),'errors':s['errors']},
      'last_combat_events':endevents,'last_health_fields':health[-80:],
      'combat_objects':{i:{k:objects.get(i,{}).get(k) for k in ('entry','level','health','movement')} for i in ids},
      'activity_totals':dict(phases),'half_hour_activity':{k:dict(v) for k,v in windows.items()}}

if __name__=='__main__':
    out=F/'level14_preparation_m6_m7_analysis_20261115.json'
    if out.exists():raise SystemExit('analysis exists')
    data=[analyze(f'level13_boar_20261114_{suffix}') for suffix in ('m6','m7')]
    out.write_text(json.dumps(data,indent=2),encoding='utf-8')
    for r in data:
        print(r['run'],json.dumps({k:r[k] for k in ('summary','entry_level_stats','outcomes','activity_totals','recovery_summaries','decode')},ensure_ascii=False))
