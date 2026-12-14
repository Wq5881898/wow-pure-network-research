"""Archive public upstream docs and route metadata without gameplay or credentials."""
import base64
import hashlib
import json
import subprocess
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'sources/agent-wow/review_20261112'


def api(endpoint):
    return json.loads(subprocess.check_output(['gh', 'api', endpoint]))


def main():
    OUT.mkdir(exist_ok=True)
    manifest = []
    def save(name, raw, url):
        target = OUT / name
        if target.exists():
            if target.read_bytes() != raw:
                raise RuntimeError(f'archive conflict: {name}')
        else:
            target.write_bytes(raw)
        manifest.append({'path': name, 'url': url, 'sha256': hashlib.sha256(raw).hexdigest(),
                         'bytes': len(raw), 'status': 'retrieved original'})
    for repo in ('agent-wow/agent-wow', 'agent-wow/agent-wow-workspace'):
        commit = api(f'repos/{repo}/commits/main')['sha']
        tree = api(f'repos/{repo}/git/trees/{commit}?recursive=1')
        save(repo.split('/')[-1] + '-tree.json', json.dumps(tree, indent=2).encode(),
             f'https://api.github.com/repos/{repo}/git/trees/{commit}?recursive=1')
        for name in ('README.md', 'AGENTS.md'):
            data = api(f'repos/{repo}/contents/{name}?ref={commit}')
            save(repo.split('/')[-1] + '-' + name, base64.b64decode(data['content']), data['html_url'])
    for name, slug in (('single-agent.html','gpt-6-astra-plays-world-of-warcraft-for-the-first-time-with-agent-wow/'),
                       ('five-agents.html','five-agents-running-on-gpt-61-sol-clear-world-of-warcrafts-ragefire-chasm-in-24-hours/')):
        url = 'https://agent-wow.sh/' + slug
        try:
            save(name, urllib.request.urlopen(url, timeout=45).read(), url)
        except Exception as exc:
            manifest.append({'url':url, 'status':'webfetch original read; direct archive fetch failed',
                             'error':str(exc), 'local_prior_archive':name})
    repo = 'Ludovicus-Maior/WoW-Pro-Guides'
    tree = api(f'repos/{repo}/git/trees/main?recursive=1')
    save('wow-pro-tree.json', json.dumps(tree, indent=2).encode(), f'https://api.github.com/repos/{repo}/git/trees/main?recursive=1')
    candidates = [r['path'] for r in tree['tree'] if any(k in r['path'].lower()
                  for k in ('barrens','durotar','12_20','12-20','10_20','10-20'))]
    print(json.dumps(candidates, indent=2))
    (OUT / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
