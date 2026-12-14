"""One-shot ordinary1715 preparation; outcomes never replace aura evidence."""
import time
import base64
from agent_wow_spell_cast_evidence import SpellCastEvidence,SpellPacketError,decode_spell

class ExitPreparation:
    def __init__(self,target,clock=time.monotonic):
        self.target=str(target);self.clock=clock;self.evidence=None;self.sent_at=None
        self.cursor=0;self.aura_until=None
        self.aura_slot=None

    def attempted(self,baseline):
        self.cursor=baseline;self.sent_at=self.clock()
        self.evidence=SpellCastEvidence(9,self.target,baseline,cast_count=1)

    def observe(self,packets):
        if not self.evidence:return
        for p in packets:
            if p['sequence']<=self.cursor:continue
            self.cursor=p['sequence']
            try:
                self.evidence.consume(p)
                if p['opcode'] in (0x495,0x496):
                    decoded=decode_spell(p['opcode'],base64.b64decode(p['payload_base64']))
                    if decoded.get('target')==self.target:
                        if p['opcode']==0x495:
                            self.aura_slot=None;self.aura_until=None
                        for a in decoded.get('auras',[]):
                            if a.get('spell')==1715 and a.get('caster')=='9':
                                self.aura_slot=a['slot'];self.aura_until=self.sent_at+a.get('duration',0)/1000
                            elif a['slot']==self.aura_slot:
                                self.aura_slot=None;self.aura_until=None
            except (SpellPacketError,ValueError,KeyError):continue

    def action(self,hp,rage,target_level,unique=True,target_dead=False):
        if target_dead:return 'dead'
        if hp<=100 or not unique:return 'exit'
        if target_level<15:return 'continue'
        if self.evidence is None:
            # Keep10rage in reserve AFTER the preparation attempt.
            if hp<=240 and rage>=200:return 'prepare'
            if hp<=200:return 'exit_unprepared'
            return 'continue'
        aura_live=self.aura_until is not None and self.clock()<self.aura_until
        bad=self.evidence.outcome in ('miss','resist','dodge','parry','immune','fail','evade','deflect','reflect','absorb')
        if hp<=220 and (bad or (not aura_live and self.clock()-self.sent_at>=.8)):
            return 'exit_unconfirmed'
        # Aura expiry is never treated as current slowdown; no second cast.
        if hp<=220 and not aura_live:return 'exit_unconfirmed'
        return 'continue'

    def record(self):
        return {'attempted':self.evidence is not None,'aura_until':self.aura_until,
                'aura_live':self.aura_until is not None and self.clock()<self.aura_until,
                'cast':self.evidence.record() if self.evidence else None}
