"""Synchronous live navigation with mandatory normal observation checkpoints."""
import json
import select
import subprocess
import time
from agent_wow_attackers import active_attackers


class PlanningYield(RuntimeError):
    pass

class BatchYield(PlanningYield):
    """Normal resumable work boundary, not a danger or session stop."""
    pass

class NavCandidateUnavailable(RuntimeError):
    """A timed-out geometry candidate after a successful safety checkpoint."""
    pass


class ObservedNav:
    def __init__(self, backend, executable, mmaps, record, *, clock=time.monotonic,
                 runner=subprocess.run, wall_budget=2.5, max_queries=3, query_timeout=1.2,
                 min_health_ratio=1.0, persistent=False, map_id=1):
        self.b=backend;self.executable=str(executable);self.mmaps=mmaps
        self.record=record;self.clock=clock;self.runner=runner
        self.wall_budget=wall_budget;self.max_queries=max_queries
        self.query_timeout=query_timeout
        self.min_health_ratio=float(min_health_ratio)
        self.persistent=bool(persistent and runner is subprocess.run)
        self.map_id=int(map_id)
        self._proc=None
        if not (0.0 < self.min_health_ratio <= 1.0):
            raise ValueError('min_health_ratio must be in (0, 1]')
        self.reset()

    def reset(self):
        self.started=self.clock();self.count=0;self._last_health=None

    def close(self, *, force=False):
        proc=self._proc;self._proc=None
        if proc is None:
            return
        try:
            if not force and proc.poll() is None and proc.stdin is not None:
                proc.stdin.write('QUIT\n')
                proc.stdin.flush()
                proc.wait(timeout=1.0)
        except Exception:
            pass
        finally:
            if proc.poll() is None:
                try:proc.kill()
                except Exception:pass
                try:proc.wait(timeout=0.5)
                except Exception:pass
            for stream in (proc.stdin,proc.stdout,proc.stderr):
                if stream is not None:
                    try:stream.close()
                    except Exception:pass

    def _ensure_proc(self):
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self.close()
        self._proc=subprocess.Popen(
            [self.executable,'--server',str(self.mmaps),str(self.map_id)],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            text=True,bufsize=1)
        return self._proc

    def _query_persistent(self, command_line, timeout):
        proc=self._ensure_proc()
        try:
            proc.stdin.write(command_line+'\n')
            proc.stdin.flush()
        except Exception as exc:
            self.close(force=True)
            raise RuntimeError(f'nav server write failed: {exc}') from exc
        ready,_,_=select.select([proc.stdout],[],[],max(0.01,float(timeout)))
        if not ready:
            self.close(force=True)
            raise subprocess.TimeoutExpired(self.executable,timeout)
        line=proc.stdout.readline()
        if not line:
            self.close(force=True)
            raise RuntimeError('nav server exited unexpectedly')
        return json.loads(line)

    def checkpoint(self):
        state=self.b.drain();me=state.get('self') or {}
        if me.get('ghost') or me.get('health',0)<=0:
            raise PlanningYield('planning checkpoint dead/ghost; separate recovery')
        health=me.get('health',0);max_health=me.get('max_health') or 0
        low_health=(max_health<=0 or (health!=max_health if self.min_health_ratio>=1.0
                                      else health<max_health*self.min_health_ratio))
        hp_dropped=(self._last_health is not None and health<self._last_health)
        self_guid=getattr(self.b,'self_guid','9')
        if (me.get('in_combat') is not False or active_attackers(state,self_guid)
                or low_health or hp_dropped):
            raise PlanningYield('planning interrupted by combat/injury; use prebound escape')
        self._last_health=health
        if not (state.get('transport_poll') or {}).get('caught_up') or state.get('errors'):
            raise PlanningYield('planning connection unknown; use prebound escape')
        return state

    def ground(self, x, y, z_hint):
        if not self.persistent:
            return None
        self.checkpoint()
        timeout=min(self.query_timeout,max(0.2,self.wall_budget-(self.clock()-self.started)))
        try:
            data=self._query_persistent(f'GROUND {x} {y} {z_hint}',timeout)
        except subprocess.TimeoutExpired:
            return None
        finally:
            self.checkpoint()
        if data.get('status')=='PASS' and isinstance(data.get('point'),list) and len(data['point'])==3:
            return [float(v) for v in data['point']]
        return None

    def warm(self, point):
        if not self.persistent:
            return False
        try:
            data=self._query_persistent(f'GROUND {point[0]} {point[1]} {point[2]}',max(3.0,self.query_timeout))
            return data.get('status')=='PASS'
        except Exception:
            return False

    def _alive_checkpoint(self):
        state=self.b.drain();me=state.get('self') or {}
        if me.get('ghost') or (me.get('health') or 0)<=0:
            raise PlanningYield('emergency escape nav aborted: dead/ghost')
        if not (state.get('transport_poll') or {}).get('caught_up') or state.get('errors'):
            raise PlanningYield('emergency escape nav aborted: connection unknown')
        return state

    def ground_escape(self, x, y, z_hint, *, timeout=0.15):
        if not self.persistent:
            return None
        self._alive_checkpoint()
        try:
            data=self._query_persistent(f'GROUND {x} {y} {z_hint}',max(0.05,float(timeout)))
        except (subprocess.TimeoutExpired, RuntimeError):
            return None
        finally:
            self._alive_checkpoint()
        if data.get('status')=='PASS' and isinstance(data.get('point'),list) and len(data['point'])==3:
            return [float(v) for v in data['point']]
        return None

    def query_escape(self, start, destination, *, timeout=0.25):
        """Fast combat-safe resident Detour query for emergency retreat straightening."""
        if not self.persistent:
            raise NavCandidateUnavailable('emergency escape nav requires resident nav')
        self._alive_checkpoint()
        began=self.clock();cursor=self.b.cursor
        row={'phase':'emergency_escape_nav','start':began,'drain_cursor_before':cursor,
             'origin':list(start),'destination':list(destination),'persistent':True}
        try:
            cmd=' '.join(map(str,[*start[:3],*destination[:3]]))
            data=self._query_persistent(cmd,max(0.05,float(timeout)))
        except subprocess.TimeoutExpired:
            row['timeout']=True
            raise NavCandidateUnavailable('emergency escape nav timeout')
        finally:
            try:self._alive_checkpoint()
            finally:
                row.update(end=self.clock(),drain_cursor_after=self.b.cursor,
                           observation_age=0,elapsed=self.clock()-began)
                self.record(row)
        if data.get('status')!='PASS':
            raise RuntimeError('nav path unavailable: '+str(data.get('error') or 'unknown error'))
        return data

    def __call__(self,start,destination):
        self.checkpoint()
        remaining=self.wall_budget-(self.clock()-self.started)
        # Reserve a full single-query timeout. Starting a normal~.8s query
        # with only .46s left creates a false timeout instead of batch yield.
        need_remaining=0.15 if self.persistent and self._proc is not None and self._proc.poll() is None else self.query_timeout
        if self.count>=self.max_queries or remaining<need_remaining:
            raise BatchYield('planning batch exhausted; yield with existing route')
        self.count+=1;began=self.clock();cursor=self.b.cursor
        row={'phase':'navigation','start':began,'drain_cursor_before':cursor,
             'origin':list(start),'destination':list(destination),'query':self.count}
        if self.persistent:
            row['persistent']=True
        try:
            if self.persistent:
                cmd=' '.join(map(str,[*start[:3],*destination[:3]]))
                data=self._query_persistent(cmd,min(self.query_timeout,remaining))
            else:
                result=self.runner([self.executable,self.mmaps,str(self.map_id),*map(str,start[:3]),
                                    *map(str,destination[:3])],capture_output=True,text=True,
                                    timeout=min(self.query_timeout,remaining))
                data=None
        except subprocess.TimeoutExpired:
            row['timeout']=True
            raise NavCandidateUnavailable('navigation candidate timeout after observed checkpoint')
        finally:
            # Includes failure and timeout: never wait for125queries to drain.
            try:self.checkpoint()
            finally:
                row.update(end=self.clock(),drain_cursor_after=self.b.cursor,
                           observation_age=0,elapsed=self.clock()-began)
                self.record(row)
        if self.persistent:
            if data.get('status')!='PASS':
                raise RuntimeError('nav path unavailable: '+str(data.get('error') or 'unknown error'))
            return data
        if result.returncode:raise RuntimeError('nav path unavailable: '+result.stderr)
        return json.loads(result.stdout)
