"""Persistent storage for named routes in the map editor."""
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3


DB = Path(__file__).resolve().parents[1] / 'data/route_library.sqlite3'
MAP_REGIONS = {'winter': {'north', 'everlook', 'south', 'overview'},
               'dustwallow': {'dustwallow', 'brackenwall'},
               'tanaris': {'tanaris', 'gadgetzan'},
               'azshara': {'azshara', 'valormok', 'bearshead'},
               'stranglethorn': {'stranglethorn', 'stranglethorn-north'},
               **{zone: {zone} for zone in ('duskwood', 'westfall', 'barrens', 'ashenvale',
                                           'elwynn', 'durotar', 'stormwind', 'orgrimmar')}}


def connect():
    db = sqlite3.connect(DB, timeout=10)
    try:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('CREATE TABLE IF NOT EXISTS routes (map TEXT, name TEXT, data TEXT NOT NULL, '
                   'PRIMARY KEY (map, name))')
        return db
    except Exception:
        db.close()
        raise


def list_routes(map_key):
    with closing(connect()) as db:
        return [{'name': name, 'data': json.loads(data)} for name, data in db.execute(
            'SELECT name, data FROM routes WHERE map = ? ORDER BY name', (map_key,))]


def validate_draft(data, map_key):
    if not isinstance(data, dict) or data.get('schema') != 'patrol-draft/v1' or data.get('source') not in MAP_REGIONS[map_key] or type(data.get('loop')) is not bool:
        raise ValueError('路线格式或地图不匹配')
    points, edges = data.get('waypoints'), data.get('edges')
    if not isinstance(points, list) or not 0 < len(points) <= 10000 or not all(
        isinstance(p, dict) and isinstance(xyz := p.get('xyz'), list) and len(xyz) == 3
        and all(type(v) in (int, float) and math.isfinite(v) for v in xyz) for p in points
    ):
        raise ValueError('路点坐标无效或数量超限')
    if 'edges' in data and (not isinstance(edges, list) or len(edges) > 20000 or not all(
        isinstance(e, list) and len(e) == 2 and e[0] != e[1]
        and all(type(i) is int and 0 <= i < len(points) for i in e) for e in edges
    )):
        raise ValueError('路线连线无效或数量超限')


def save_route(map_key, name, data, overwrite=False):
    validate_draft(data, map_key)
    sql = 'INSERT INTO routes (map, name, data) VALUES (?, ?, ?)'
    if overwrite:
        sql += ' ON CONFLICT(map, name) DO UPDATE SET data=excluded.data'
    with closing(connect()) as db, db:
        db.execute(sql, (map_key, name, json.dumps(data, ensure_ascii=False, allow_nan=False)))


def delete_route(map_key, name):
    with closing(connect()) as db, db:
        return db.execute('DELETE FROM routes WHERE map = ? AND name = ?', (map_key, name)).rowcount > 0
