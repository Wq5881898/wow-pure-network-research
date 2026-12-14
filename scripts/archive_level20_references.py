"""Pin selected public route and unmerged controller references; never deploy."""
import base64
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'sources/agent-wow/review_20261112'


def api(path):
    return json.loads(subprocess.check_output(['gh','api',path]))


def main():
    rows = []
    def store(name, raw, url):
        path = OUT / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.read_bytes() != raw:
            raise RuntimeError('source conflict: '+name)
        if not path.exists():
            path.write_bytes(raw)
        rows.append({'path':name,'url':url,'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw)})
    repo='Ludovicus-Maior/WoW-Pro-Guides'
    sha=api(f'repos/{repo}/commits/main')['sha']
    for path in ('WoWPro_Archive/WoWPro_Leveling/Vanilla/01_12_Elidion_Durotar.lua',
                 'WoWPro_Archive/WoWPro_Leveling/Vanilla/12_21_Hosho_The_Barrens.lua',
                 'WoWPro_Archive/WoWPro_Leveling/Wrath/Horde/WOTLK_VAN_14_22_The_Barrens.lua'):
        d=api(f'repos/{repo}/contents/{path}?ref={sha}')
        store('routes/'+Path(path).name,base64.b64decode(d['content']),d['html_url'])
    repo='agent-wow/agent-wow-workspace'
    pr=api(f'repos/{repo}/pulls/18')
    store('pr18-metadata.json',json.dumps(pr,indent=2).encode(),pr['html_url'])
    sha=pr['head']['sha']
    tree=api(f'repos/{repo}/git/trees/{sha}?recursive=1')
    store('pr18-tree.json',json.dumps(tree,indent=2).encode(),f'https://api.github.com/repos/{repo}/git/trees/{sha}?recursive=1')
    paths=['journal/2026-11-02-leveling-roadmap.md','docs/data-sources.md','data/profiles/warrior.json',
           'data/quests/durotar.json','data/routes/durotar.json','modules/README.md']
    paths += ['scripts/growth/metrics.py','scripts/growth/quest_runtime.py',
              'scripts/growth/machine.py','scripts/growth/routes.py',
              'scripts/growth/inventory_runtime.py','scripts/growth/character_runtime.py',
              'lib/wow/trainer.go','lib/wow/quest.go','lib/wow/movement.go']
    paths += [r['path'] for r in tree['tree'] if r['path'].startswith('scripts/')
              and r['path'].endswith('.md')]
    for path in paths:
        try:
            d=api(f'repos/{repo}/contents/{path}?ref={sha}')
            store('pr18/'+path,base64.b64decode(d['content']),d['html_url'])
        except subprocess.CalledProcessError:
            continue
    issues=api(f'repos/{repo}/issues?state=all&per_page=100')
    selected=[{k:i[k] for k in ('number','title','body','html_url','state')} for i in issues if i['number'] in (1,2,3,7,8,9,11,18)]
    store('upstream-issues.json',json.dumps(selected,indent=2).encode(),f'https://api.github.com/repos/{repo}/issues?state=all&per_page=100')
    (OUT/'reference-manifest.json').write_text(json.dumps(rows,indent=2),encoding='utf-8')
    print(json.dumps({'archived':len(rows),'pr18_code_candidates':[r['path'] for r in tree['tree']
          if r['path'].startswith('scripts/') and any(k in r['path'] for k in ('growth','quest','recover','nav','combat','metric'))]},indent=2))


if __name__=='__main__':
    main()
