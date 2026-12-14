"""Single-use route-owned selection actions; never mutate route geometry."""
from dataclasses import dataclass
from agent_wow_route_scope import route_hash
import math

@dataclass(frozen=True)
class PendingAction:
    action:str
    target_guid:str
    cursor:int
    route_id:str
    route_hash:str
    origin:tuple

    @classmethod
    def select(cls,guid,cursor,route,origin):
        return cls('select',guid,cursor,route['route_id'],route_hash(route),tuple(origin))

    def matches(self,route,origin,cursor):
        return (self.route_id==route['route_id'] and self.route_hash==route_hash(route)
                and cursor>=self.cursor and math.dist(self.origin,origin)<=.15)

def consume(holder,route,origin,cursor):
    pending=holder.pop('pending_action',None)
    if pending is None:return None
    if not isinstance(pending,PendingAction) or not pending.matches(route,origin,cursor):return None
    return pending
