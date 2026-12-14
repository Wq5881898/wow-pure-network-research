"""Best-effort in-memory exit evidence; no polling, retries or control changes."""
import hashlib
import json
import time

class ExitTelemetry:
    def __init__(self,backend,record,clock=time.time):
        self.b=backend;self.record=record;self.clock=clock;self.current=None

    def begin(self,route,guid=None):
        try:
            self.current={'epoch':self.clock(),'enemy_guid':guid or (self.b.target or {}).get('guid'),
                'origin':list(self.b.submitted_position[:3]),'route_origin':route.get('origin'),
                'enemy_reference':route.get('enemy_reference'),
                'route_hash':hashlib.sha256(json.dumps(route['points'],sort_keys=True).encode()).hexdigest(),
                'cursor':self.b.cursor,'minimum':(self.b.state.get('self') or {}).get('health'),
                'chunks':[],'skill_attempts':[]}
            self.record.setdefault('exit_evidence',[]).append(self.current)
        except Exception:self.current=None

    def wrap_rpc(self,rpc):
        def call(method,params,*args,**kwargs):
            started=self.clock();before=self.b.cursor
            reply=rpc(method,params,*args,**kwargs)
            try:
                if self.current and method in ('bridge.follow_path','bridge.hamstring','bridge.stop_attack'):
                    me=self.b.state.get('self') or {};hp=me.get('health')
                    if hp is not None:self.current['minimum']=min(self.current.get('minimum',hp) or hp,hp)
                    row={'method':method,'request_epoch':started,'reply_epoch':self.clock(),
                         'cursor_before':before,'cursor_after':self.b.cursor,'health':hp,
                         'combat':me.get('in_combat'),'reply':reply}
                    if method=='bridge.follow_path':
                        row['points']=params.get('points');self.current['chunks'].append(row)
                    else:self.current['skill_attempts'].append(row)
            except Exception:pass
            return reply
        return call

    def observe(self,state):
        try:
            if not self.current:return
            me=state.get('self') or {};hp=me.get('health')
            if hp is not None:self.current['minimum']=min(self.current.get('minimum',hp) or hp,hp)
            self.current['last_cursor']=self.b.cursor
            if me.get('in_combat') is False:
                self.current['combat_clear_epoch']=self.clock()
        except Exception:pass
