"""AzerothCore3.3.5 Spell.cpp/Unit.cpp inbound spell result prefixes.

GO hit/miss lists use raw64-bit GUIDs; source/caster header is packed.
Trailing SpellCastTargets/flag payload is preserved, not guessed/consumed.
"""
import struct
import base64

MISS={0:'hit',1:'miss',2:'resist',3:'dodge',4:'parry',5:'block',6:'evade',
      7:'immune',8:'immune',9:'deflect',10:'absorb',11:'reflect'}
class SpellPacketError(ValueError):pass
class Reader:
    def __init__(self,data):self.data=data;self.offset=0
    def take(self,fmt):
        size=struct.calcsize('<'+fmt)
        if self.offset+size>len(self.data):raise SpellPacketError('truncated '+fmt)
        values=struct.unpack_from('<'+fmt,self.data,self.offset);self.offset+=size
        return values[0] if len(values)==1 else values
    def packed(self):
        mask=self.take('B');guid=0
        for i in range(8):
            if mask&(1<<i):guid|=self.take('B')<<(8*i)
        return str(guid)

def decode_spell(opcode,data):
    r=Reader(data);out={'opcode':opcode}
    if opcode in (0x131,0x132):
        out.update(source=r.packed(),caster=r.packed())
        count,spell,flags,server_time=r.take('BIII')
        out.update(cast_count=count,spell=spell,flags=flags)
        out['server_time' if opcode==0x132 else 'cast_time_ms']=server_time
        if opcode==0x132:
            hits=[str(r.take('Q')) for _ in range(r.take('B'))];misses=[]
            for _ in range(r.take('B')):
                target=str(r.take('Q'));reason=r.take('B');row={'target':target,'reason':reason,'outcome':MISS.get(reason,'unknown')}
                if reason==11:row['reflect_result']=r.take('B')
                misses.append(row)
            out.update(hits=hits,misses=misses)
    elif opcode==0x130:
        count,spell,reason=r.take('BIB');out.update(cast_count=count,spell=spell,reason=reason,outcome='fail')
    elif opcode in (0x133,0x2a6):
        out['caster']=r.packed();count,spell,reason=r.take('BIB');out.update(cast_count=count,spell=spell,reason=reason,outcome='fail')
    elif opcode==0x24b:
        spell,caster,flag,count=r.take('IQBI')
        if count>(len(data)-r.offset)//9:raise SpellPacketError('invalid miss count')
        out.update(spell=spell,caster=str(caster),flag=flag,misses=[])
        for _ in range(count):
            target,reason=r.take('QB');out['misses'].append({'target':str(target),'reason':reason,'outcome':MISS.get(reason,'unknown')})
    elif opcode==0x260:
        caster,target,spell,flag=r.take('QQIB');out.update(caster=str(caster),target=str(target),spell=spell,flag=flag,outcome='resist')
    elif opcode in (0x495,0x496):
        out['target']=r.packed();auras=[]
        while r.offset<len(data):
            slot,spell=r.take('BI');row={'slot':slot,'spell':spell}
            if spell:
                flags,level,stacks=r.take('BBB');row.update(flags=flags,level=level,stacks=stacks)
                if not flags&8:row['caster']=r.packed()
                if flags&32:row['max_duration'],row['duration']=r.take('II')
            auras.append(row)
        out['auras']=auras
    else:return None
    out['parsed_bytes']=r.offset;out['trailing_hex']=data[r.offset:].hex()
    return out

class SpellCastEvidence:
    def __init__(self,caster,target,baseline,cast_count=0,spell=1715):
        self.caster=str(caster);self.target=str(target);self.baseline=baseline
        self.cast_count=cast_count;self.spell=spell;self.events=[];self.outcome='unknown';self.aura_confirmed=False
    def consume(self,packet):
        if packet['sequence']<=self.baseline:return
        decoded=decode_spell(packet['opcode'],base64.b64decode(packet['payload_base64']))
        if not decoded:return
        if 'auras' in decoded:
            if decoded['target']!=self.target:return
            matched=[a for a in decoded['auras'] if a['spell']==self.spell and a.get('caster')==self.caster]
            if not matched:return
            self.aura_confirmed=True
        else:
            if decoded.get('spell')!=self.spell or decoded.get('caster',self.caster)!=self.caster:return
            if decoded.get('cast_count',self.cast_count)!=self.cast_count:return
            if self.target in decoded.get('hits',[]):self.outcome='hit'
            for m in decoded.get('misses',[]):
                if m['target']==self.target:self.outcome=m['outcome']
            if decoded.get('outcome')=='fail':self.outcome='fail'
            if decoded.get('outcome')=='resist' and decoded.get('target')==self.target:self.outcome='resist'
        self.events.append(dict(decoded,sequence=packet['sequence'],monotonic_ms=packet['monotonic_ms']))
    def record(self):
        return dict(caster=self.caster,target=self.target,baseline=self.baseline,cast_count=self.cast_count,
                    spell=self.spell,outcome=self.outcome,aura_confirmed=self.aura_confirmed,events=self.events,
                    provenance='inbound captured opcode; RPC/rage not used as result')
