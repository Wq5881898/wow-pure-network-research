"""Replay the fixed Asq P2 original-client capture. Sequence numbers are slice-relative."""
import argparse
import hashlib
import io
import json
import math
from pathlib import Path
import re

from tools.flight_evidence import Reader, constants, movement, packet_stream
from tools.motion_replay import document


SHA256 = '950c47aebd1da882d3cbae62f04b422f588e1e1fdbbc6657545e8d7d367669bf'


def require(ok, context):
    if not ok:
        raise ValueError(f'P2 mismatch: {context}')


def audit(raw, source):
    require(hashlib.sha256(raw).hexdigest() == SHA256, 'wrong slice')
    rows = dict(enumerate(packet_stream(io.BytesIO(raw)), 1))
    require(len(rows) == 6470 and len({v[2] for v in rows.values()}) == 1, 'session')
    codes = constants(source/'game/Server/Protocol/Opcodes.h')
    flags = constants(source/'game/Entities/Unit/UnitDefines.h')
    shared = constants(source/'shared/SharedDefines.h')
    result = {}

    def packet(seq, name, client=False):
        direction, _, _, op, data = rows[seq]
        require(direction == (b'CMSG' if client else b'SMSG') and op == codes[name], seq)
        return Reader(data)

    def move(seq, name, counter=None):
        r = packet(seq, name, True)
        require(r.guid() == '10', seq)
        if counter is not None:
            require(r.u32() == counter, seq)
        m = movement(r, flags, allow_transport=True)
        if counter is not None:
            require(r.take(4) == bytes(4) and not m['can_fly'] and m['airborne'], seq)
        r.end()
        return m

    def system(seq):
        r = packet(seq, 'SMSG_MESSAGECHAT')
        require(r.u8() == shared['CHAT_MSG_SYSTEM'] and r.u32() == shared['LANG_UNIVERSAL'], seq)
        require(r.unpack('QIQ') == (0, 0, 0), seq)
        text = r.take(r.u32())
        require(text.endswith(b'\0') and r.u8() == 0, seq)
        r.end()
        return text[:-1].decode('ascii')

    def gps(seq, offset, map_id, local):
        require(system(seq-1).startswith(f'Map: {map_id} ('), seq)
        match = re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)', system(seq))
        require(match, seq)
        pos = list(map(float, match.groups()))
        text = system(offset)
        require(text.startswith('Transport offset: '), offset)
        relative = list(map(float, text.split(': ')[1].split(', ')))
        require(len(relative) == 4 and all(abs(a-b) <= .0051 for a,b in zip(relative, local)), offset)
        return dict(seq=seq, xyz=pos[:3], o=pos[3], origin='server', state='transport')

    def replay(name, map_id, samples, clock):
        for s in samples:
            s['t'] = clock(s['seq']) - clock(samples[0]['seq'])
        views = {'lift': 'thunder-bluff', 'ship_0': 'stranglethorn', 'ship_1': 'barrens',
                 'zeppelin_0': 'tirisfal-glades', 'zeppelin_1': 'durotar',
                 'water_4102': 'durotar', 'water_4468': 'durotar'}
        result[name] = document(samples, map_id, views[name], 'Asq P2 20261221 ' + name)

    land = 'MSG_MOVE_FALL_LAND'
    for seq in (651, 1271, 3770):
        require(move(seq, 'CMSG_MOVE_CHNG_TRANSPORT')['transport']['guid'] == '0', seq)
    lift = move(1035, land)['transport']
    roof = move(496, land)['transport']
    require(roof['guid'] == lift['guid'] != '0' and roof['local_xyzo'][2] > 12, 'roof')
    samples = [gps(i, i+4, 1, lift['local_xyzo']) for i in (1045,1058,1077,1088,1102,1117,1133)]
    z = [s['xyz'][2] for s in samples]
    require(z[0] > z[1] > z[2] > z[3] < z[4] < z[5] < z[6] and abs(z[0]-z[6]) < .01, 'lift')
    replay('lift', 1, samples, lambda i: rows[i][1])

    # Player.cpp: on a transport NEW_WORLD contains local XYZO, never a replay point.
    for name, entry, legs, observations in (
        ('ship', 20808, [(1511,1513,1518,1418,1587),(1826,1828,1832,1701,1894)],
         [(0,1418,1453,1458),(1,1701,1705,1710)]),
        ('zeppelin', 164871, [(2665,2667,2672,2054,2747),(3397,3399,3403,2772,3476)],
         [(0,2054,2109,2113),(1,2772,2777,2781),(1,2772,3203,3207)])):
        guid = None
        for dest, (pending, world, ack, before, after) in zip((1,0), legs):
            r = packet(pending, 'SMSG_TRANSFER_PENDING')
            require(r.unpack('III') == (dest, entry, 1-dest), pending)
            r.end()
            r = packet(world, 'SMSG_NEW_WORLD')
            require(r.u32() == dest, world)
            local = r.floats(4)
            r.end()
            packet(ack, 'MSG_MOVE_WORLDPORT_ACK', True).end()
            a = move(before, land if dest else 'MSG_MOVE_STOP_STRAFE')['transport']
            b = move(after, land)['transport']
            guid = guid or a['guid']
            require(guid == a['guid'] == b['guid'] != '0', world)
            require(max(math.dist(x['local_xyzo'], local) for x in (a,b)) < .001, world)
        for map_id in (0,1):
            samples = []
            for region, seq, point, offset in observations:
                if region != map_id:
                    continue
                m = move(seq, land if not map_id else 'MSG_MOVE_STOP_STRAFE')
                if not samples:
                    samples.append(dict(seq=seq, xyz=m['xyz'], o=m['o'], origin='client_sent', state='transport'))
                s = gps(point, offset, map_id, m['transport']['local_xyzo'])
                # Sparse observations are not a sailing route.
                s['break_before'] = True
                samples.append(s)
            replay(f'{name}_{map_id}', map_id, samples, lambda i: rows[i][1])

    for request, ack, swim, exit_water, stop in ((4100,4102,4104,4139,4157),(4466,4468,4477,4496,4515)):
        r = packet(request, 'SMSG_MOVE_UNSET_CAN_FLY')
        require(r.guid() == '10', request)
        counter = r.u32()
        r.end()
        moves = {ack: move(ack, 'CMSG_MOVE_SET_CAN_FLY_ACK', counter)}
        names = {codes[n]: n for n in (land, 'MSG_MOVE_START_SWIM', 'MSG_MOVE_STOP_SWIM',
                 'MSG_MOVE_HEARTBEAT', 'MSG_MOVE_START_FORWARD', 'MSG_MOVE_STOP')}
        for i in range(ack+1, stop+1):
            direction, _, _, op, _ = rows[i]
            if direction == b'CMSG' and op in names:
                moves[i] = move(i, names[op])
        for op, seq in (('MSG_MOVE_START_SWIM',swim),('MSG_MOVE_STOP_SWIM',exit_water),(land,exit_water+1)):
            require([i for i in moves if rows[i][3] == codes[op]] == [seq], op)
        require(moves[swim]['fall_ms'] == moves[swim]['clock']-moves[ack]['clock'], swim)
        require(moves[ack]['xyz'][2] > 0 > moves[swim]['xyz'][2], swim)
        for key in ('clock','xyz'):
            require(moves[exit_water][key] == moves[exit_water+1][key], exit_water)
        samples = []
        for i,m in moves.items():
            swimming = bool(int(m['flags'],16) & flags['MOVEMENTFLAG_SWIMMING'])
            require(swimming == (swim <= i < exit_water) and 'transport' not in m, i)
            state = 'swim' if swimming else 'falling' if m['airborne'] else 'ground'
            sample = dict(seq=i, xyz=m['xyz'], o=m['o'], origin='client_sent', state=state)
            if samples and m['clock'] - moves[samples[-1]['seq']]['clock'] > 500:
                sample['break_before'] = True
            samples.append(sample)
        replay(f'water_{ack}', 1, samples, lambda i: moves[i]['clock'])
    require(not any(v[3] in (codes['SMSG_MOVE_KNOCK_BACK'], codes['CMSG_MOVE_KNOCK_BACK_ACK'])
                    for v in rows.values()), 'unexpected knockback')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pkt', type=Path)
    parser.add_argument('--source', type=Path, default=Path('C:/Azerothcore/azerothcore-wotlk/src/server'))
    parser.add_argument('--export', type=Path)
    args = parser.parse_args()
    for name, doc in audit(args.pkt.read_bytes(), args.source).items():
        print(name, len(doc['samples']), doc['duration_ms'])
        if args.export:
            with (args.export/f'motion_asq_p2_{name}_atlas.json').open('x', encoding='utf-8') as f:
                json.dump(doc, f, allow_nan=False, indent=2)
