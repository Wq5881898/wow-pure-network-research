"""Create an independent observation plan using the south anchor and learned spots."""
import json
from pathlib import Path

ROOT = Path('data/stages')
BASE = ROOT / '54_56_felwood_jadefire_south.json'
OUT = ROOT / '55_jadefire_sweep_trial.json'
MEM = OUT.with_name(OUT.stem + '_spawns.json')
# Southern spur, eastern shoulder, central junction, outer western pocket,
# inner return. Nearby pairs are swept from the same waypoint.
ORDER = [13, 12, 11, 10, 30, 9, 8, 7, 6, 5, 25, 4, 3, 14, 16,
         17, 29, 18, 19, 20, 21, 22, 28, 23, 31, 24, 15, 27, 2, 1, 26]

if __name__ == '__main__':
    spec = json.loads(BASE.read_text(encoding='utf-8'))
    memory = json.loads(Path(spec['spawn_memory_file']).read_text(encoding='utf-8'))
    assert set(ORDER) == {s['id'] for s in memory['spots']} and len(set(ORDER)) == len(ORDER)
    assert not OUT.exists() and not MEM.exists(), 'existing trial assets; refusing to overwrite'
    memory['sweep_ids'] = ORDER
    spec.update(spawn_memory_file=MEM.as_posix(), visible_patrol_hint=False)
    for path, obj in ((MEM, memory), (OUT, spec)):
        with path.open('x', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write('\n')
