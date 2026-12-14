"""Progress diagnosis is distinct from movement/transport safety."""
class ProgressGuard:
    def __init__(self):
        self.last_xp=None;self.used=False;self.deadline=None;self.events=[]

    def sync(self,last_xp):
        if self.last_xp!=last_xp:
            self.last_xp=last_xp;self.used=False;self.deadline=None

    def permit(self,now,last_xp,due,move,fight,field_deadline,*,known_spawn):
        self.sync(last_xp)
        end=max(now,due)+move+fight+20
        if end>=field_deadline:return False
        if end<last_xp+600:return True
        if self.deadline is not None:return end<=self.deadline
        if self.used or not known_spawn or due-now>300 or now-last_xp>=1200:return False
        self.used=True;self.deadline=min(end+5,last_xp+1200,field_deadline)
        self.events.append({'epoch':now,'diagnosis':'known spawn one finite delayed probe',
                            'lastXP':last_xp,'due':due,'deadline':self.deadline})
        return end<=self.deadline

    def active(self,now,last_xp):
        self.sync(last_xp)
        return self.deadline is not None and now<self.deadline

    def completed(self,now,live):
        self.events.append({'epoch':now,'probe_live':bool(live),'deadline':self.deadline})
        # One attempt consumed, not renewed by observation timestamps.
        if not live:self.deadline=None
