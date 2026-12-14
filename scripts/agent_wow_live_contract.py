"""Auditable live target identity and finite nonprogress evidence."""
import math
from agent_wow_combat_control import estimated_position


def live_target(state, session_id, guid, accepted_origin, cursor, stream_ms):
    if not session_id or not (state.get('transport_poll') or {}).get('caught_up') or state.get('errors'):
        raise ValueError('live session/transport unknown')
    obj=next((o for o in state.get('visible_objects',[]) if o.get('guid')==guid),None)
    if not obj or obj.get('type_id')!=3 or not obj.get('movement') or obj.get('health',0)<=0:
        raise ValueError('selected GUID missing/dead/static-only')
    if not 14<=obj.get('level',99)<=17 or obj.get('rank',0)!=0:
        raise ValueError('selected level/rank disallowed')
    pos,source=estimated_position(obj,stream_ms);motion=obj.get('server_motion') or {}
    return obj,{'session_id':session_id,'guid':guid,'level':obj['level'],'health':obj['health'],
                'player_accepted_origin':list(accepted_origin),'cursor':cursor,'stream_ms':stream_ms,
                'target_position_estimate':pos[:3],'position_source':source,
                'motion_source_sequence':motion.get('source_sequence'),
                'motion_age_ms':stream_ms-motion.get('received_monotonic_ms',stream_ms),
                'motion_path':motion.get('path_xyz'),'position_scope':'server-directed estimate, not confirmed instantaneous arrival'}


class Nonprogress:
    def __init__(self, limit=2): self.limit=limit;self.hits={}
    def reject(self,guid,origin,reason,cursor):
        key=(guid,tuple(round(x,1) for x in origin),reason)
        self.hits[key]=self.hits.get(key,0)+1
        return self.hits[key]>=self.limit
