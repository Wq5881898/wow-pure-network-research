from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import subprocess
import json
import math
import struct
import sqlite3
import route_library_store as library
from route_preview_data import REGIONS, WINTERSPRING_NORTH, terrain, obstacles, region_map_id

root = Path(__file__).resolve().parent.parent
configured_spawn_zones = dict.fromkeys(('dustwallow', 'brackenwall'), 15) | dict.fromkeys(('tanaris', 'gadgetzan'), 440) | dict.fromkeys(('azshara', 'valormok', 'bearshead'), 16)
configured_spawn_zones.update(stranglethorn=33, duskwood=10, westfall=40, barrens=17, ashenvale=331)
configured_spawn_zones.update(elwynn=12, durotar=14, stormwind=1519, orgrimmar=1637)
configured_spawn_zones['western-plaguelands'] = 28
WINTERSPRING_GPS_STAGE = '57_60_winterspring_wintergps'
planned_stages = {'winterspring-wintergps': WINTERSPRING_GPS_STAGE, 'gadgetzan': '40_44_tanaris_gadgetzan', 'valormok': '44_48_azshara_valormok', 'bearshead': '48_51_azshara_bearshead_ne'}
planned_stages.update({stage: stage for stage in (
    '12_13_barrens_farwatch', '13_15_barrens_kurall_north', '15_18_barrens_kurall_south',
    '19_20_barrens_nw', '21_22_barrens_south', '24_26_barrens_south_beasts',
    '27_30_ashenvale_splintertree',
    '01_05_durotar_valley_of_trials', '03_05_durotar_valley_scorpids',
    '05_09_durotar_razorhill_south', '09_12_durotar_farwatch_east',
)})
three = root / '.cache/route-viewer/node_modules/three'
assets = {'/': ('text/html; charset=utf-8', root / 'scripts/route_preview_3d.html'),
          '/viewer.js': ('text/javascript', root / 'scripts/route_preview_viewer.js'),
          '/preview-dustwallow-ooze': ('application/json', root / 'data/stages/dustwallow_ooze_route.json'),
          '/three.module.js': ('text/javascript', three / 'build/three.module.min.js'),
          '/three.core.min.js': ('text/javascript', three / 'build/three.core.min.js'),
          '/OrbitControls.js': ('text/javascript', three / 'examples/jsm/controls/OrbitControls.js'),
          '/PointerLockControls.js': ('text/javascript', three / 'examples/jsm/controls/PointerLockControls.js'),
          '/preview3d': ('text/html; charset=utf-8', root / 'scripts/route_preview_3d.html'),
          '/felwood-jadefire-map.png': ('image/png', root / 'data/stages/jadefire_designer_basemap.png'),
          '/winterspring-map.png': ('image/png', root / 'data/stages/winterspring_designer_basemap.png'),
          '/felwood-jadefire-spawns.json': ('application/json', root / 'data/stages/54_56_felwood_jadefire_south_spawns.json')}
asset_aliases = {'/basemap.png': '/felwood-jadefire-map.png', '/winter-map.png': '/winterspring-map.png',
                 '/spots.json': '/felwood-jadefire-spawns.json'}


class Handler(BaseHTTPRequestHandler):
    def send_json(self, obj, status=200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def write_route(self, map_key):
        origin = self.headers.get('Origin')
        if origin and origin != 'http://' + self.headers.get('Host', ''):
            return self.send_json({'error': '请求来源不匹配'}, 403)
        if map_key not in library.MAP_REGIONS or self.headers.get_content_type() != 'application/json':
            return self.send_json({'error': '地图或请求格式无效'}, 400)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 2_000_000:
                return self.send_json({'error': '路线文件大小无效'}, 400)
            item = json.loads(self.rfile.read(size))
            name = item.get('name') if isinstance(item, dict) else None
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
                raise ValueError('路线名称须为 1–120 个字符')
            name = name.strip()
            if item.get('action') == 'delete':
                if not library.delete_route(map_key, name):
                    return self.send_json({'error': '路线不存在'}, 404)
            elif item.get('action') == 'save':
                library.save_route(map_key, name, item.get('data'), item.get('overwrite') is True)
            else:
                raise ValueError('未知路线操作')
        except sqlite3.IntegrityError:
            return self.send_json({'error': '已有同名路线'}, 409)
        except (ValueError, TypeError, OverflowError) as exc:
            return self.send_json({'error': str(exc)}, 400)
        except (OSError, sqlite3.Error):
            return self.send_json({'error': '服务器无法写入路线库'}, 503)
        return self.send_json({'ok': True, 'name': name})

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path == '/route-library':
            return self.write_route(library.canonical_map(url.query))
        if url.path != '/preview-path':
            return self.send_error(404)
        if self.headers.get('Content-Type') != 'application/json':
            return self.send_error(415)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 512:
                return self.send_error(400)
            points = json.loads(self.rfile.read(size))
            region = library.canonical_source(url.query) or WINTERSPRING_NORTH
            if region not in REGIONS:
                return self.send_error(400)
            x0, x1, y0, y1 = REGIONS[region]
            if not isinstance(points, list) or len(points) != 2 or not all(
                isinstance(p, list) and len(p) == 3 and all(type(v) in (int,float) and math.isfinite(v) for v in p)
                and x0 <= p[0] <= x1 and y0 <= p[1] <= y1 and -200 <= p[2] <= 1500 for p in points):
                return self.send_error(400)
        except (ValueError, OverflowError):
            return self.send_error(400)
        try:
            result = subprocess.run(['wsl.exe','-d','WoWLab','-u','wowlab','--cd', '/mnt/c/APP/opencode/project/wow pure network','--','python3','-B','scripts/route_preview_data.py',str(region_map_id(region))], input=json.dumps(points), capture_output=True, text=True, timeout=22, check=True)
            self.send_json(json.loads(result.stdout))
        except (subprocess.SubprocessError, OSError, ValueError):
            self.send_json({'error': 'Detour 查询未返回结果'})

    def do_GET(self):
        url = urlsplit(self.path)
        key = url.path
        if key == '/route-sources':
            return self.send_json({
                'schema': 'patrol-draft/v1',
                'sources': [
                    {'source': source, 'map': map_key, 'map_id': region_map_id(source)}
                    for map_key, sources in sorted(library.MAP_REGIONS.items())
                    for source in sorted(sources)
                ],
            })
        if key == '/route-library':
            map_key = library.canonical_map(url.query)
            if map_key not in library.MAP_REGIONS:
                return self.send_json({'error': '请选择有效地图'}, 400)
            try:
                return self.send_json(library.list_routes(map_key))
            except (OSError, sqlite3.Error, ValueError):
                return self.send_json({'error': '服务器无法读取路线库'}, 503)
        if key == '/preview-winter-original' or key == '/preview-planned-route':
            plan = url.query
            if key == '/preview-winter-original' or plan == 'wintergps':
                plan = 'winterspring-wintergps'
            stage_id = planned_stages.get(plan)
            if not stage_id:
                return self.send_error(404)
            stage = json.loads((root / 'data/stages' / (stage_id + '.json')).read_text(encoding='utf-8'))
            points = []
            for leg in stage['legs']:
                for point in leg:
                    if not points or point != points[-1]:
                        points.append(point)
            if points and points[0] == points[-1]:
                points.pop()
            return self.send_json(points)
        if key == '/preview-spawns':
            region = library.canonical_source(url.query)
            if region not in REGIONS:
                return self.send_error(400)
            x0, x1, y0, y1 = REGIONS[region]
            if region in configured_spawn_zones or region == 'stranglethorn-north':
                from route_preview_spawns import configured_spawns
                try:
                    zones = (33, 10) if region == 'stranglethorn-north' else (configured_spawn_zones[region],)
                    points = {tuple(p) for zone in zones for p in configured_spawns(zone, region_map_id(region))}
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, struct.error):
                    return self.send_error(503, 'World spawn data unavailable')
                return self.send_json([p for p in points if x0 <= p[0] <= x1 and y0 <= p[1] <= y1])
            if region not in library.MAP_REGIONS['winterspring']:
                return self.send_json([])
            stage = WINTERSPRING_GPS_STAGE
            memory = json.loads((root / 'data/stages' / (stage + '_spawns.json')).read_text(encoding='utf-8'))
            return self.send_json([p for s in memory['spots'] if (p := s.get('pos') or s.get('nav_pos'))
                                   and x0 <= p[0] <= x1 and y0 <= p[1] <= y1])
        if key == '/preview-dustwallow-routes':
            path = root.parent / 'WoW自动化预研/scripts/wowclient/routes/dustwallow_37_40_routes_config.json'
            try:
                config = json.loads(path.read_text(encoding='utf-8-sig'))
                if config['map_id'] != 1:
                    raise ValueError('Unexpected map')
                routes = {}
                for name in ('grinding_loop', 'theramore_vendor_highway'):
                    points = [p['world_xyz'] for p in config[name]['waypoints']]
                    if not all(len(p) == 3 and all(math.isfinite(v) for v in p) for p in points):
                        raise ValueError('Invalid world coordinates')
                    routes[name] = points
            except (OSError, ValueError, TypeError, KeyError):
                return self.send_error(503, 'Route config unavailable or invalid')
            return self.send_json(routes)
        if key == '/preview-terrain':
            region = library.canonical_source(url.query) or WINTERSPRING_NORTH
            return self.send_json(terrain(region)) if region in REGIONS else self.send_error(400)
        if key == '/preview-obstacles':
            region = library.canonical_source(url.query) or WINTERSPRING_NORTH
            return self.send_json(obstacles(region)) if region in REGIONS else self.send_error(400)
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
        asset = assets.get(asset_aliases.get(key, key))
        if not asset or not asset[1].is_file():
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
    with ThreadingHTTPServer((addr, 8817), Handler) as server:
        library.migrate_legacy_maps()
        server.serve_forever()
