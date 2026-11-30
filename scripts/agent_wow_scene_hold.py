"""Persisted software scene holds, separate from permanent danger GUIDs."""
import hashlib
import json
import math
from pathlib import Path

def geometry_hash(route):
    return hashlib.sha256(json.dumps({k:route[k] for k in ('out','back')},sort_keys=True).encode()).hexdigest()

def quantized(position):
    return tuple(round(float(x)/5) for x in position[:3])

def risk_signature(neighbors):
    rows=sorted((o.get('guid'),o.get('entry'),o.get('level'),quantized(o['position']))
                for o in neighbors if o.get('position'))
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()

def held(obj,route):
    # Merely changing timestamps, view node, or minor motion is not a review.
    records=route.get('scene_holds')
    if records is None:
        path=Path('.cache/level18_scene_holds.json')
        records=json.loads(path.read_text()) if path.exists() else {}
    record=records.get(obj.get('guid'))
    return bool(record and not record.get('reviewed_release'))

def release(record,route,neighbors,*,reviewed):
    if not reviewed:return False
    changed=(geometry_hash(route)!=record['route_hash'] and
             risk_signature(neighbors)!=record['neighbor_signature'])
    if changed:record['reviewed_release']=True
    return changed
