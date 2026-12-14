"""Same-fight patrol handoff; callbacks use prebound routes, never combat nav."""
import time

from agent_wow_attackers import active_attackers
from agent_wow_combat_control import fight
from warrior_hamstring import Hamstring, HamstringEvidence


class PatrolCombat:
    def __init__(self, backend, retreat, rest, record, book, stance, range_evidence,
                 continuation, clock=time.monotonic):
        self.b, self.retreat, self.rest, self.record = backend, retreat, rest, record
        self.book, self.stance, self.range_evidence = book, stance, range_evidence
        self.continuation, self.clock = continuation, clock

    def recover(self, route, reason):
        result = self.retreat(self.b, self.b.observe(), route)
        self.record('recovery', {'reason': reason, 'result': result})
        if not result or not result.get('combat_cleared'):
            raise RuntimeError('patrol recovery not cleared')
        self.rest()

    def fight(self, target, route, gate):
        b = self.b
        b.target = target
        controller = Hamstring(b)
        exited = [False]
        class ExitFight(Exception):
            pass
        def refresh(forced_reason=None):
            state = b.drain()
            me = state['self']
            current = next((o for o in state['visible_objects'] if o['guid'] == target['guid']), None)
            if current and current.get('health') == 0:
                return current
            attackers = {o['guid'] for o in active_attackers(state, '9')}
            unknown = not (state.get('transport_poll') or {}).get('caught_up') or state.get('errors')
            danger = (forced_reason or unknown or not current or me.get('ghost')
                      or me.get('health', 0) <= 100 or attackers - {target['guid']})
            if danger:
                # No large report before movement. Same ordering for every exit.
                b.rpc('bridge.stop_attack', {})
                if current and not unknown and attackers == {target['guid']}:
                    rg = self.range_evidence(b, state, target['guid'])
                    ev = HamstringEvidence(target['guid'], frozenset(self.book),
                                           self.stance(state).get('form', -1),
                                           rg.get('distance_yards', 999), self.clock(),
                                           rg.get('verified', False), True)
                    controller.dispatch(state, ev)  # one-shot, no aura wait/retry
                exited[0] = True
                self.recover(route, forced_reason or 'actualHP/identity/transport')
                raise ExitFight()
            return current
        try:
            result = fight(b.rpc, b.drain, target['guid'], b.submitted_position[:3],
                           b.stream_now, budget=38, refresh_target=refresh,
                           start_range=5, contact_evidence=gate.get('contact'),
                           escape_path_planned=True,
                           continuation=lambda state, obj: self.continuation(
                               state, obj, target['guid'], route, b.submitted_position[:3]),
                           forced_exit=lambda reason, state: refresh(reason),
                           hard_budget=90, no_progress_seconds=15)
            self.record('fight', {'guid': target['guid'], 'result': result})
            return result
        except ExitFight:
            self.record('fight_exit', {'guid': target['guid'], 'recovered': exited[0]})
            return None
