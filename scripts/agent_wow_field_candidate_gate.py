"""One runtime negative-cache gate shared by selection and contact planning."""
import time
from agent_wow_candidate_memory import CandidateMemory
from agent_wow_route_scope import route_hash

class FieldCandidateGate:
    def __init__(self,danger,record):
        self.memory=CandidateMemory(danger);self.record=record;self.members=();self.context={}
    def observe(self,route,guids,risks):
        self.members=tuple(sorted(guids));self.memory.observe(route['route_id'],guids)
        self.context={'routehash':route_hash(route),'risks':risks}
    def allowed(self,guid,entrypoint):
        kw=dict(self.context,now=time.time(),entrypoint=entrypoint)
        ok=self.memory.allowed(guid,**kw) and self.memory.pool_allowed(self.members,**kw)
        if not ok:
            self.record['negative_cache_skips']=self.record.get('negative_cache_skips',0)+1
        return ok
    def failed(self,guid,reason):
        kw=dict(self.context,now=time.time(),reason=reason,ttl=275)
        self.memory.record(guid,**kw);self.memory.record_pool(self.members,**kw)
        self.record.setdefault('negative_cache_events',[]).append(dict(guid=guid,members=self.members,**kw))
