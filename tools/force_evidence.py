"""Read-only audit of root/unroot and speed ACKs from one real worldserver PKT."""
import argparse
from collections import Counter
import json
from pathlib import Path

from flight_evidence import Reader, constants, movement, packet_stream

SCENARIOS = ('root_cycle', 'ground_moving_speed', 'falling_speed')


def coverage(pairs, flags):
    travel = sum(flags['MOVEMENTFLAG_'+k] for k in ('FORWARD','BACKWARD','STRAFE_LEFT','STRAFE_RIGHT'))
    not_ground = sum(flags['MOVEMENTFLAG_'+k] for k in (
        'ROOT','SWIMMING','FLYING','FALLING','FALLING_FAR','DISABLE_GRAVITY','ONTRANSPORT'))
    counts = dict.fromkeys(SCENARIOS, 0)
    root = None
    for p in pairs:
        if p['kind'] == 'MOVE_ROOT':
            root = p
        elif p['kind'] == 'MOVE_UNROOT':
            if root and root['request'] < p['request'] and root['ack'] < p['ack']:
                counts['root_cycle'] += 1
            root = None
        elif p['kind'] in ('RUN_SPEED_CHANGE', 'RUN_BACK_SPEED_CHANGE', 'WALK_SPEED_CHANGE'):
            mask = int(p['flags'],16)
            if (p['airborne'] and not p['flying'] and p.get('descending_observed')
                    and not mask & (flags['MOVEMENTFLAG_SWIMMING'] | flags['MOVEMENTFLAG_DISABLE_GRAVITY'])):
                counts['falling_speed'] += 1
            elif mask & travel and not mask & not_ground:
                counts['ground_moving_speed'] += 1
    return counts


def audit(stream, source, guid):
    codes = constants(source/'Server/Protocol/Opcodes.h')
    flags = constants(source/'Entities/Unit/UnitDefines.h')
    kinds = ['MOVE_ROOT', 'MOVE_UNROOT', 'RUN_SPEED_CHANGE', 'SWIM_SPEED_CHANGE',
             'WALK_SPEED_CHANGE', 'RUN_BACK_SPEED_CHANGE', 'SWIM_BACK_SPEED_CHANGE',
             'TURN_RATE_CHANGE', 'PITCH_RATE_CHANGE', 'FLIGHT_SPEED_CHANGE', 'FLIGHT_BACK_SPEED_CHANGE']
    requests = {codes['SMSG_FORCE_'+k]: k for k in kinds}
    replies = {codes['CMSG_FORCE_'+k+'_ACK']: k for k in kinds}
    moving = sum(flags['MOVEMENTFLAG_'+name] for name in (
        'FORWARD BACKWARD STRAFE_LEFT STRAFE_RIGHT PITCH_UP PITCH_DOWN FALLING FALLING_FAR '
        'ASCENDING DESCENDING SPLINE_ELEVATION').split())
    pending, pairs, issues = {}, [], []
    seen = set()
    peer = None
    airborne = {}
    motion_ops = {codes[k] for k in ('MSG_MOVE_JUMP','MSG_MOVE_HEARTBEAT','MSG_MOVE_FALL_LAND','MSG_MOVE_START_SWIM','CMSG_MOVE_SET_FLY')}
    for seq, (direction, tick, socket, op, raw) in enumerate(packet_stream(stream), 1):
        request = direction == b'SMSG'
        if request and op in (codes['SMSG_NEW_WORLD'], codes['MSG_MOVE_TELEPORT_ACK']):
            airborne.pop(socket, None)
            continue
        if not request and op in motion_ops:
            r = Reader(raw)
            if r.guid() == str(guid):
                m = movement(r,flags)
                r.end()
                if m['airborne']:
                    airborne[socket] = m
                else:
                    airborne.pop(socket,None)
            continue
        kind = (requests if request else replies).get(op)
        if not kind:
            continue
        r = Reader(raw)
        if r.guid() != str(guid):
            continue
        if peer is None:
            peer = socket
        if socket != peer:
            raise ValueError('multiple sessions; select one capture')
        counter = r.u32()
        key = (kind, counter)
        if request and kind == 'RUN_SPEED_CHANGE':
            r.u8()
        info = None if request else movement(r, flags)
        speed = None if kind.startswith('MOVE_') else r.floats(1)[0]
        r.end()
        if request:
            if key in seen:
                issues.append(f'duplicate request #{seq}')
            seen.add(key)
            pending[key] = (seq, tick, speed)
            continue
        original = pending.pop(key, None)
        if not original:
            issues.append(f'unmatched ACK #{seq}')
            continue
        mask = int(info['flags'], 16)
        rooted = bool(mask & flags['MOVEMENTFLAG_ROOT'])
        if rooted and mask & moving:
            issues.append(f'rooted while moving #{seq}')
        pending_root = bool(mask & flags['MOVEMENTFLAG_PENDING_ROOT'])
        if pending_root and (rooted or not info['airborne']):
            issues.append(f'invalid pending root #{seq}')
        if kind.startswith('MOVE_') and (rooted or pending_root) != (kind == 'MOVE_ROOT'):
            issues.append(f'root state mismatch #{seq}')
        if speed != original[2]:
            issues.append(f'speed mismatch #{seq}')
        # The stock jump tail carries launch speed even on descent. Compare
        # two actual heights on the same fall clock, not the sign of jump[0].
        prior = airborne.get(socket)
        if info['airborne'] and prior:
            elapsed = (info['clock'] - prior['clock']) % 2**32
            if 0 < elapsed <= 1000 and abs(info['fall_ms']-prior['fall_ms']-elapsed) <= 2:
                dz = info['xyz'][2]-prior['xyz'][2]
                info.update(descending_observed=dz < -.001, mean_vz=dz*1000/elapsed)
        if info['airborne']:
            airborne[socket] = info
        else:
            airborne.pop(socket,None)
        if pairs and original[0] < pairs[-1]['request']:
            issues.append(f'ACKs reordered at #{seq}')
        pairs.append(dict(kind=kind, counter=counter, request=original[0], ack=seq,
                          delay_ms=(tick-original[1]) % 2**32, speed=speed, **info))
    if pending:
        issues.append(f'{len(pending)} requests without matching ACK')
    if not pairs:
        issues.append('no matching forced movement exchanges')
    return dict(counts=Counter(p['kind'] for p in pairs), coverage=coverage(pairs,flags), pairs=pairs, issues=issues)


def replay_acks(report, map_id, view):
    if report['issues'] or not report['pairs']:
        raise ValueError('no verified ACK pairs')
    rows = []
    for p in report['pairs']:
        t = (p['clock']-report['pairs'][0]['clock']) % 2**32
        if rows and t < rows[-1]['t']:
            raise ValueError('ACK clock regressed')
        row = dict(t=t, xyz=p['xyz'], o=p['o'], seq=p['ack'], origin='client_sent', state=p['kind'])
        if rows:
            # ACKs are sparse, not a continuous track, even if close in time.
            row['break_before'] = True
        # No instantaneous velocity is guaranteed by these ACKs.
        rows.append(row)
    return dict(schema='motion-replay/v1', name='Client force ACK observations', map_id=map_id,
                source=view, duration_ms=rows[-1]['t'], samples=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path)
    parser.add_argument('--guid', type=int, required=True)
    parser.add_argument('--require', nargs='+', choices=SCENARIOS, default=[])
    parser.add_argument('--replay',type=Path)
    parser.add_argument('--map-id',type=int)
    parser.add_argument('--view')
    parser.add_argument('--game', type=Path, default=Path('C:/Azerothcore/azerothcore-wotlk/src/server/game'))
    args = parser.parse_args()
    with args.capture.open('rb') as stream:
        report = audit(stream, args.game, args.guid)
    for key in args.require:
        if not report['coverage'][key]:
            report['issues'].append(f'missing scenario: {key}')
    if args.replay and not report['issues']:
        if args.map_id is None or not args.view:
            parser.error('specify the single map and view verified by GPS')
        data = replay_acks(report, args.map_id, args.view)
        with args.replay.open('x',encoding='utf-8') as stream:
            json.dump(data,stream,allow_nan=False,indent=2)
    print(json.dumps(report, indent=2))
    raise SystemExit(int(bool(report['issues'])))
