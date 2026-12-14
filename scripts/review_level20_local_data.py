"""Cross-check guide quest IDs against local world data, SELECT only."""
import json
import os
import subprocess
from pathlib import Path
from check_route_safety import database_settings, MYSQL

ROOT=Path(__file__).resolve().parents[1]
IDS=[837,835,806,828,840,842,1505,1498,1502,1503,844,845,869,871,872,5041,848,
     870,877,880,903,881,905,887,890,892,888,895,894,900,901,902,855,850,851,852,
     867,875,876,865,3281,899,4921,3921,3922,858,863]


def main():
    host,port,user,password,db=database_settings()
    def query(sql):
        p=subprocess.run([MYSQL,'-h',host,'-P',port,'-u',user,'-N','-B','-e',sql],
                         env={**os.environ,'MYSQL_PWD':password},capture_output=True,text=True,
                         timeout=60,check=True)
        return [r.split('\t') for r in p.stdout.splitlines()]
    schema=query(f'SHOW COLUMNS FROM `{db}`.quest_template')
    names={r[0] for r in schema}
    selected=[n for n in ('ID','LogTitle','QuestLevel','MinLevel','RewardXPDifficulty','RewardMoney',
                          'RequiredNpcOrGo1','RequiredNpcOrGoCount1','RequiredItemId1','RequiredItemCount1') if n in names]
    quests=query('SELECT '+','.join('`'+n+'`' for n in selected)+f' FROM `{db}`.quest_template WHERE ID IN ('+
                 ','.join(map(str,IDS))+') ORDER BY QuestLevel,ID')
    report={'scope':'read-only local DB; guide IDs are candidates, not accepted/completed quests',
            'columns':selected,'quests':[dict(zip(selected,row)) for row in quests],
            'missing_ids':sorted(set(IDS)-{int(row[0]) for row in quests})}
    path=ROOT/'results/pure_network/level10_20_guide_local_crosscheck_20261112.json'
    with path.open('x',encoding='utf-8') as f:json.dump(report,f,ensure_ascii=False,indent=2)
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
