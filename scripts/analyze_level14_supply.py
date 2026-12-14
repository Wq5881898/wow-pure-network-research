"""Read-only local world database supply survey, explicitly map1 only."""
import os,subprocess,json,math
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
CONFIG=Path(r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\configs\worldserver.conf')
MYSQL=r'C:\Program Files\MySQL\MySQL Server 8.4\bin\mysql.exe'
for line in CONFIG.read_text(encoding='utf-8',errors='ignore').splitlines():
    if line.strip().startswith('WorldDatabaseInfo'):
        host,port,user,pw,db=line.split('"')[1].split(';');break
q=f'''SELECT c.guid,c.id1,t.name,t.minlevel,t.maxlevel,t.rank,t.faction,t.type,c.position_x,c.position_y,c.position_z,c.spawntimesecs,c.wander_distance,c.MovementType
FROM `{db}`.creature c JOIN `{db}`.creature_template t ON t.entry=c.id1
WHERE c.map=1 AND c.position_x BETWEEN -150 AND 950 AND c.position_y BETWEEN -4450 AND -3450
AND t.rank=0 AND t.maxlevel>=9 AND t.minlevel<=11 AND t.type<>8
ORDER BY c.id1,c.guid'''
r=subprocess.run([MYSQL,'-h',host,'-P',port,'-u',user,'-N','-B','-e',q],env=dict(os.environ,MYSQL_PWD=pw),capture_output=True,text=True,timeout=60)
if r.returncode:raise RuntimeError(r.stderr)
keys=['guid','entry','name','minlevel','maxlevel','rank','faction','type','x','y','z','respawn_seconds','wander','movement_type']
rows=[]
for line in r.stdout.splitlines():
    parts=line.split('\t'); d=dict(zip(keys,parts))
    for k in keys:
        if k!='name':d[k]=float(d[k]) if k in ('x','y','z','wander') else int(d[k])
    d['distance_from_current']=math.dist([d['x'],d['y'],d['z']],[346.195,-3926.42,32.4736])
    rows.append(d)
out=ROOT/'results/pure_network/level14_map1_supply_20261115.json'
if out.exists():raise SystemExit('evidence exists')
out.write_text(json.dumps({'scope':'static spawn supply only; not live safety/path proof','map':1,'rows':rows},indent=2))
for d in sorted(rows,key=lambda d:d['distance_from_current']):
    print(d)
