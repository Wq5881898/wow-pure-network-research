"""Use learned Battle Shout only with observed rage; confirm the self aura."""
import base64
import time
from agent_wow_worldstate import Reader


def aura_records(raw):
    r = Reader(raw)
    guid = r.guid()
    rows = []
    while r.pos < len(raw):
        slot, spell = r.u8(), r.u32()
        row = {'guid':guid, 'slot':slot, 'spell':spell}
        if spell:
            flags = r.u8()
            row.update(flags=flags, level=r.u8(), stacks=r.u8())
            if not flags & 0x08:
                row['caster'] = r.guid()
            if flags & 0x20:
                row.update(max_duration=r.u32(), duration=r.u32())
        rows.append(row)
    return rows


class BattleShout:
    def __init__(self, backend):
        self.backend = backend
        self.cursor = 0
        self.expires = 0
        self.last_attempt = -100
        self.counter = 0
        self.records = []

    def update(self, state):
        now = time.monotonic()
        for event in state.get('event_log', []):
            if event.get('sequence', 0) <= self.cursor:
                continue
            self.cursor = max(self.cursor, event['sequence'])
            if event.get('opcode') not in (0x495,0x496):
                continue
            for aura in aura_records(base64.b64decode(event['payload_base64'])):
                if aura['guid'] == self.backend.self_guid and aura['spell'] == 6673:
                    self.expires = now + aura.get('duration', 120000)/1000
                    self.records.append({'confirmed':True, 'aura_sequence':event['sequence'],
                                         'remaining_ms':aura.get('duration')})
        return state

    def tick(self, state):
        self.update(state)
        me = state['self']
        powers = me.get('powers') or []
        now = time.monotonic()
        if (not me.get('ghost') and me.get('health',0)>0 and len(powers)>1
                and powers[1]>=100 and self.expires-now<5 and now-self.last_attempt>=10):
            self.last_attempt = now
            self.counter = (self.counter+1)%256
            reply = self.backend.rpc('bridge.battle_shout', {'castCount':self.counter})
            self.records.append({'dispatched_at':now,'rage_before':powers[1],'reply':reply})
