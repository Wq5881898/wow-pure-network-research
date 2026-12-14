from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import subprocess
import json

root = Path(__file__).resolve().parent.parent
assets = {'/': ('text/html; charset=utf-8', root / 'scripts/jadefire_route_designer.html'),
          '/basemap.png': ('image/png', root / 'data/stages/jadefire_designer_basemap.png'),
          '/winter-map.png': ('image/png', root / 'data/stages/winterspring_designer_basemap.png'),
          '/spots.json': ('application/json', root / 'data/stages/54_56_felwood_jadefire_south_spawns.json')}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        key = urlsplit(self.path).path
        if key.startswith('/plans/'):
            stages = root / 'data/stages'
            choices = {p.name[:-len('_spawns.json')]: p for p in stages.glob('*_spawns.json') if p.with_name(p.name.replace('_spawns.json','.json')).is_file()}
            if key == '/plans/index':
                obj = sorted(choices)
            elif key[7:] in choices:
                name = key[7:]
                stage = json.loads((stages / (name+'.json')).read_text(encoding='utf-8'))
                memory = json.loads(choices[name].read_text(encoding='utf-8'))
                obj = dict(spots=memory['spots'], sweep_ids=memory.get('sweep_ids'), tour=memory.get('tour'), patrol=stage.get('patrol'), dynamic=stage.get('default_flags',{}).get('dynamic_patrol',False))
            else:
                return self.send_error(404)
            data=json.dumps(obj).encode();self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
        asset = assets.get(key)
        if not asset:
            return self.send_error(404)
        mime, path = asset
        data = path.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == '__main__':
    addr = subprocess.check_output(['tailscale', 'ip', '-4'], text=True).strip()
    ThreadingHTTPServer((addr, 8817), Handler).serve_forever()
