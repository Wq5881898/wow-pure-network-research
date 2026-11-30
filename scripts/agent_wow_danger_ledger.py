"""Evidence-backed local failed-target ledger; never removes prior danger."""
import json
import os
import time
from pathlib import Path

from agent_wow_cycle_boundary import FAILED_TARGETS


class DangerPersistenceError(RuntimeError):
    pass


def load_danger(path):
    path=Path(path)
    rows=json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(rows,dict):
        raise DangerPersistenceError('danger ledger invalid root')
    return rows


def apply_danger(path, exclusions=None):
    rows=load_danger(path)
    for guid,record in rows.items():
        FAILED_TARGETS[guid]=record['reason']
    if exclusions is not None:
        exclusions.permanent.update(FAILED_TARGETS)
    return rows


def record_unit_outcome(path, unit, exclusions, *, now=time.time,
                        confirmed_shape_danger=False, confirmed_recovery_failure=False):
    """Persist only explicit danger evidence, not every unsuccessful attempt.

    Call at the real unit terminal boundary before selecting another target.
    On write failure the caller must resolve combat and end the safe segment.
    """
    selected=unit.get('selected') or {};guid=selected.get('guid')
    if not guid:
        return {'persisted':False,'reason':'no selected GUID'}
    final=unit.get('final') or {};hp=final.get('health')
    outcome=unit.get('outcome')
    low=(outcome!='target_dead' and isinstance(hp,(int,float)) and hp<=100
         and outcome in ('aura unconfirmed escape','aura confirmed escape',
                         'health/time/attacker exit','actual_low_health_exit'))
    if not (low or confirmed_shape_danger or confirmed_recovery_failure):
        return {'persisted':False,'reason':'ordinary terminal outcome; existing danger retained'}
    reason=('actualHP<=100 exit' if low else 'confirmed unsafe exit geometry'
            if confirmed_shape_danger else 'confirmed recovery failure')
    record={'guid':guid,'entry':selected.get('entry'),'level':selected.get('level'),
            'health':hp,'outcome':outcome,'reason':reason,'recorded_at':now(),
            'unit_started_at':unit.get('started_at'),'unit_finished_at':unit.get('finished_at'),
            'cursor':unit.get('cursor')}
    path=Path(path)
    try:
        rows=load_danger(path)
        if guid in rows:
            return dict(rows[guid],persisted=True,existing=True)
        rows[guid]=record
        temporary=path.with_suffix(path.suffix+'.tmp')
        with temporary.open('w',encoding='utf-8') as handle:
            json.dump(rows,handle,indent=2)
            handle.flush();os.fsync(handle.fileno())
        temporary.replace(path)
        # Read-after-write validates the published record, not just write return.
        if load_danger(path)[guid]!=record:
            raise DangerPersistenceError('danger ledger verification mismatch')
    except (OSError,ValueError,KeyError) as exc:
        # Block in this process even when durability failed, but never claim
        # this memory-only exclusion survives another run.
        exclusions.permanent.add(guid)
        raise DangerPersistenceError('danger ledger write failed: '+str(exc)) from exc
    FAILED_TARGETS[guid]=reason
    exclusions.permanent.add(guid)
    return dict(record,persisted=True,existing=False)
