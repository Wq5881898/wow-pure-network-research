"""Read-only, narrow PKT 3.1 audit for an isolated AzerothCore GM flight test.

No game connection. No raw chat, socket identifiers or authentication material in output.
See PacketLog.cpp, ChatHandler.cpp, Unit::SetCanFly, WorldSession::ReadMovementInfo,
MiscHandler.cpp::HandleMoveFlagChangeOpcode and MovementHandler.cpp.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from agent_wow_worldstate import Reader


def constants(path):
    return {name: int(value, 0) for name, value in re.findall(
        r'^\s*(\w+)\s*=\s*(0x[0-9a-fA-F]+|\d+)\s*,', path.read_text(encoding='utf-8'), re.M)}


def packet_stream(stream):
    header = struct.Struct('<3sHBI4s40xIII')
    fields = header.unpack(stream.read(header.size))
    if fields[:4] != (b'PKT', 0x301, ord('T'), 12340) or fields[-1]:
        raise ValueError('expected AzerothCore build 12340 PKT v3.1')
    record = struct.Struct('<4sIIII20sI')
    while raw := stream.read(record.size):
        direction, _, tick, extra, size, socket, opcode = record.unpack(raw)
        if direction not in (b'CMSG', b'SMSG') or extra != 20 or not 4 <= size <= 2**20+4:
            raise ValueError('invalid packet header')
        data = stream.read(size-4)
        if len(data) != size-4:
            raise ValueError('truncated packet')
        yield direction, tick, socket, opcode, data


def movement(r, flags, *, allow_transport=False):
    mask, extra, clock = r.u32(), r.u16(), r.u32()
    pos = r.floats(4)
    fields = {}
    if mask & flags['MOVEMENTFLAG_ONTRANSPORT']:
        if not allow_transport:
            raise ValueError('transport not supported for isolated flight capture')
        transport = dict(guid=r.guid(), local_xyzo=r.floats(4), time=r.u32(), seat=r.unpack('b')[0])
        if extra & flags['MOVEMENTFLAG2_INTERPOLATED_MOVEMENT']:
            transport['time2'] = r.u32()
        fields['transport'] = transport
    if (mask & (flags['MOVEMENTFLAG_FLYING'] | flags['MOVEMENTFLAG_SWIMMING']) or
            extra & flags['MOVEMENTFLAG2_ALWAYS_ALLOW_PITCHING']):
        r.floats(1)
    fall_ms = r.u32()
    jump = None
    if mask & flags['MOVEMENTFLAG_FALLING']:
        jump = r.floats(4)
    if mask & flags['MOVEMENTFLAG_SPLINE_ELEVATION']:
        r.floats(1)
    return dict(clock=clock, flags=hex(mask), xyz=pos[:3], o=pos[3], fall_ms=fall_ms, jump=jump,
                airborne=bool(mask & flags['MOVEMENTFLAG_FALLING']),
                can_fly=bool(mask & flags['MOVEMENTFLAG_CAN_FLY']),
                flying=bool(mask & flags['MOVEMENTFLAG_FLYING']), **fields)


def audit(stream, source, guid):
    game = source / 'game'
    codes = constants(game/'Server/Protocol/Opcodes.h')
    flags = constants(game/'Entities/Unit/UnitDefines.h')
    shared = constants(source/'shared/SharedDefines.h')
    moves = {codes[k]: k for k in ('CMSG_MOVE_SET_FLY', 'MSG_MOVE_START_ASCEND', 'MSG_MOVE_STOP_ASCEND',
                                   'MSG_MOVE_START_DESCEND', 'MSG_MOVE_HEARTBEAT', 'MSG_MOVE_FALL_LAND',
                                   'MSG_MOVE_JUMP', 'MSG_MOVE_STOP', 'MSG_MOVE_START_FORWARD',
                                   'MSG_MOVE_START_STRAFE_LEFT','MSG_MOVE_START_STRAFE_RIGHT','MSG_MOVE_STOP_STRAFE')}
    changes = {codes['SMSG_MOVE_SET_CAN_FLY']: True, codes['SMSG_MOVE_UNSET_CAN_FLY']: False}
    ack = codes['CMSG_MOVE_SET_CAN_FLY_ACK']
    result = {'commands': [], 'flight_pairs': [], 'moves': [], 'issues': []}
    pending = {}
    connection = None
    for seq,(direction,tick,peer,op,data) in enumerate(packet_stream(stream),1):
        client = direction == b'CMSG'
        if client and op == codes['CMSG_MESSAGECHAT']:
            r = Reader(data)
            channel, lang = r.u32(), r.u32()
            if channel != shared['CHAT_MSG_SAY'] or lang != shared['LANG_COMMON']:
                continue
            msg = r.string().strip().lower()
            r.end()
            if msg in ('.gps','.gm on','.gm off','.gm fly on','.gm fly off'):
                if connection is None:
                    connection = peer
                if peer != connection:
                    raise ValueError('multiple test sockets; isolate Asq')
                result['commands'].append(dict(seq=seq,command=msg))
            continue
        if not ((client and (op in moves or op == ack)) or (not client and op in changes)):
            continue
        r = Reader(data)
        if r.guid() != str(guid):
            continue
        if connection is None:
            connection = peer
        if peer != connection:
            raise ValueError('different sockets; isolate one session')
        if not client:
            counter = r.u32()
            r.end()
            if counter in pending:
                raise ValueError('reused flight change counter')
            pending[counter] = (seq, tick, changes[op])
        elif op == ack:
            counter = r.u32()
            payload = movement(r, flags)
            # MiscHandler reads an unused uint32; build 12340 sends the bit
            # patterns of 1.0f/0.0f (Asq capture records 234 and 1193).
            tail = r.take(4).hex()
            r.end()
            request = pending.pop(counter, None)
            if request is None or payload['can_fly'] != request[2] or tail != ('0000803f' if request[2] else '00000000'):
                result['issues'].append(f'unmatched or inconsistent flight ack at {seq}')
                continue
            result['flight_pairs'].append(dict(request=request[0], ack=seq, enabled=request[2], tail=tail, counter=counter,
                                                delay_ms=(tick-request[1]) % 2**32, **payload))
        else:
            result['moves'].append(dict(seq=seq, opcode=moves[op], **movement(r, flags)))
            r.end()
    if pending:
        result['issues'].append(f'{len(pending)} flight changes without ACK')
    pairs = result['flight_pairs']
    commands = [p for p in result['commands'] if p['command'].startswith('.gm fly')]
    if [p['enabled'] for p in pairs] != [True,False]:
        result['issues'].append('need exactly one enable and one disable pair')
    if [p['command'] for p in commands] != ['.gm fly on','.gm fly off']:
        result['issues'].append('need both explicit fly commands in order')
    if not result['issues']:
        on, off = pairs
        if not commands[0]['seq'] < on['request'] < on['ack'] < commands[1]['seq'] < off['request'] < off['ack']:
            result['issues'].append('out-of-order command or ACK')
        flights = [p for p in result['moves'] if on['ack'] < p['seq'] < commands[1]['seq'] and p['flying']]
        if not flights or max(p['xyz'][2] for p in flights) <= max(on['xyz'][2],off['xyz'][2]) + .1:
            result['issues'].append('no clear ascent and return between permission changes')
        if off['flying'] or any(p['flying'] or p['can_fly'] for p in result['moves'] if p['seq'] > off['ack']):
            result['issues'].append('flight flag remains after disable')
        landings = [p for p in result['moves'] if p['opcode']=='MSG_MOVE_FALL_LAND' and on['ack'] < p['seq'] < commands[1]['seq']]
        if (len(landings)!=1 or landings[0]['flying'] or landings[0]['airborne'] or
                not flights or landings[0]['seq']<=flights[-1]['seq'] or off['airborne']):
            result['issues'].append('expected one grounded landing before disable')
    result['counts'] = Counter(p['opcode'] for p in result['moves'])
    return result


def export_replay(report, map_id, source):
    if report['issues']:
        raise ValueError('cannot export an unverified flight sequence')
    rows = []
    on, off = report['flight_pairs']
    for move in report['moves']:
        if not on['ack'] < move['seq'] < off['request']:
            continue
        if not rows:
            start = move['clock']
        t = (move['clock'] - start) % 2**32
        if rows and t < rows[-1]['t']:
            raise ValueError('movement clock regressed')
        mode = 'flying' if move['flying'] else 'falling' if move['airborne'] else 'ground'
        sample = dict(t=t, origin='client_sent', xyz=move['xyz'], o=move['o'], state=mode, seq=move['seq'])
        if rows and t-rows[-1]['t']>500:
            sample['break_before'] = True
        rows.append(sample)
    return dict(schema='motion-replay/v1', name='Client flight - recorded movements', map_id=map_id,
                source=source, duration_ms=rows[-1]['t'], samples=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path)
    parser.add_argument('--guid', type=int, default=10)
    parser.add_argument('--replay', type=Path)
    parser.add_argument('--map-id',type=int)
    parser.add_argument('--view')
    parser.add_argument('--source', type=Path, default=Path('C:/Azerothcore/azerothcore-wotlk/src/server'))
    args = parser.parse_args()
    with args.capture.open('rb') as stream:
        report = audit(stream, args.source, args.guid)
    if args.replay and not report['issues']:
        if args.map_id is None or not args.view:
            parser.error('provide --map-id and --view confirmed by GPS')
        data = export_replay(report, args.map_id, args.view)
        with args.replay.open('x', encoding='utf-8') as out:
            json.dump(data,out,indent=2,allow_nan=False)
    print(json.dumps(report, indent=2))
    raise SystemExit(int(bool(report['issues'])))
