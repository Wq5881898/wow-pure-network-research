"""Small integration of PR18 MetricsWindow sampling policy (see docs/195).

Keeps 15-minute server-observed progress and separately reports wall-clock time.
Level transitions use the previous next-XP value; larger jumps are not invented.
"""
import time


class RouteMetrics:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.started = clock()
        self.samples = []
        self.earned = 0
        self.previous = None

    def observe(self, progress):
        now = self.clock()
        current = (progress['level'], progress['xp'], progress.get('next_xp'))
        if self.previous and self.previous[1] is not None and current[1] is not None:
            level, xp, required = self.previous
            if current[0] == level:
                self.earned += max(0, current[1]-xp)
            elif current[0] == level+1 and required is not None:
                self.earned += max(0, required-xp)+current[1]
        self.previous = current
        self.samples.append((now, self.earned))
        self.samples = [s for s in self.samples if now-s[0] <= 900][-500:]
        active = delta = 0
        for a,b in zip(self.samples,self.samples[1:]):
            gap = b[0]-a[0]
            if 0 < gap <= 120:
                active += gap
                delta += b[1]-a[1]
        wall = now-self.started
        return {'window_seconds':900,'window_active_seconds':active,
                'xp_per_hour_active':delta*3600/active if active else None,
                'earned_xp_observed':self.earned,'wall_seconds':wall,
                'xp_per_hour_wall':self.earned*3600/wall if wall else None}
