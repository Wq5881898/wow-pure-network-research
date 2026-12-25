"""Shared pure-network session bootstrap and a contract-shaped backend.

The bootstrap is the same code path the read-only bridge probe uses, so both
entry points exercise the same module build, relay and login sequence.
"""
import json
import math
import os
import shutil
import subprocess
import threading
import time
import urllib.request
from agent_wow_activity import ActivityRecorder, timed_operation
from pathlib import Path

from wsl_lab_connect import Relay, Server, relay_gateway, root
from agent_wow_combat_control import estimated_position, fight
from agent_wow_exit_recovery import (ESCAPE_MAX_ANCHOR_YARDS,
                                    ESCAPE_MIN_DISTANCE_YARDS,
                                    LEASH_RADIUS_YARDS)
from agent_wow_loot_evidence import item_pushes
from agent_wow_contract import Observation
from agent_wow_position import landing_evidence, movement_sequence
from agent_wow_position_context import PositionContext
from agent_wow_session_supervisor import settle
from agent_wow_worldstate import IncrementalWorld, replay
from agent_wow_transport_evidence import (ConnectionEvidence, session_process_evidence,
                                         query_core_evidence)

work = Path.home() / "wow-research"
folder = work / "bridge-live"
module = folder / "modules/bridge"
MMAPS = os.environ.get('AGENT_WOW_MMAPS', r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\data\mmaps')
NAV = Path(os.environ.get('AGENT_WOW_NAV', str(root / '.cache/agent-wow-nav-build/Release/agent_wow_nav.exe')))

# A drop is a cliff only when it is BOTH more than 5 yards AND steeper than
# this ratio (about 35 degrees). The strict 5 yard rule refuses ramps as
# well, which stranded the character on a plateau 26 yards above its target
# (2026-11-01 b32_u1: "route drops more than 5 yards; refusing cliff path"),
# and it also refused the escape route whenever that route descended.
SLOPE_TOLERANCE = 0.7


def ensure_bridge_module():
    module.mkdir(parents=True, exist_ok=True)
    for source in (root / "probes/AgentWowBridge").iterdir():
        if source.is_file():
            shutil.copy2(source, module / source.name)
    env = {**os.environ, "GOPROXY": "https://goproxy.cn,direct", "CGO_ENABLED": "0", "GOBIN": str(work / "bin")}
    (work / "bin").mkdir(exist_ok=True)
    subprocess.run(["go", "install", "google.golang.org/protobuf/cmd/protoc-gen-go@v1.36.10"], env=env, check=True, timeout=120)
    subprocess.run(["go", "install", "google.golang.org/grpc/cmd/protoc-gen-go-grpc@v1.5.1"], env=env, check=True, timeout=120)
    env["PATH"] = str(work / "bin") + ":" + env["PATH"]
    subprocess.run(["go", "mod", "edit", f"-replace=github.com/agent-wow/agent-wow={work/'agent-wow'}"], cwd=module, env=env, check=True)
    subprocess.run(["protoc", "-I", ".", f"-I{work/'agent-wow'}", "--include_imports", "--descriptor_set_out=module.pb", "--go_out=.", "--go_opt=module=wow-research/bridge", "--go-grpc_out=.", "--go-grpc_opt=module=wow-research/bridge", "module.proto"], cwd=module, env=env, check=True)
    subprocess.run(["go", "mod", "tidy"], cwd=module, env=env, check=True, timeout=120)
    subprocess.run(["go", "test", "./..."], cwd=module, env=env, check=True, timeout=120)
    subprocess.run(["go", "build", "-trimpath", "-o", "module", "."], cwd=module, env=env, check=True, timeout=120)
    config = json.loads((work / "live/config.yaml").read_text())
    config["module_dir"] = str(folder / "modules")
    (folder / "config.yaml").write_text(json.dumps(config))


class LiveSession:
    """Relay pair plus the character session process."""

    def __init__(self, run_id, char_guid='9'):
        self.run_id = run_id
        self.char_guid = str(char_guid)
        self.logpath = root / f"results/pure_network/agent_wow_bridge_{run_id}.log"
        self.process = None
        self.servers = []
        self.log = None

    def start(self):
        for port in (3724, 8085):
            server = Server(("127.0.0.1", port), Relay)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.servers.append(server)
        self.log = self.logpath.open("w")
        cli = os.environ.get('AGENT_WOW_CLI', str(work / 'agent-wow-cli'))
        self.process = subprocess.Popen([cli, "--config", str(folder / "config.yaml"), "char", "play", self.char_guid], stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and self.process.poll() is None:
            self.log.flush()
            if "world session ready" in self.logpath.read_text():
                break
            time.sleep(.2)
        self.log.flush()
        if "world session ready" not in self.logpath.read_text():
            raise RuntimeError("bridge session not ready")
        return self

    def close(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=40)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        for server in self.servers:
            server.shutdown()
            server.server_close()
        if self.log:
            self.log.close()
        self.servers = []


class PureNetworkBackend:
    """Contract backend over the pure-network bridge."""

    def __init__(self, run_id, self_guid='9', advisory=False, enforce=False,
                 combat_config=None, checkpoint_interval_seconds=5.0):
        self.run_id = run_id
        self.self_guid = self_guid
        self.checkpoint_interval_seconds = float(checkpoint_interval_seconds)
        self._last_checkpoint_wall = None
        self._checkpoint_cursor = -1
        self._checkpoint_defer_depth = 0
        # Advisory records the combat recovery state machine's decisions into
        # the existing evidence without changing dispatch order, outcome
        # strings or start_sent_once semantics. It is opt-in and never
        # enforces a decision.
        self.advisory = bool(advisory)
        # Enforcement: the combat recovery state machine may veto further
        # dispatch. It is off by default and separate from the advisory
        # recording, because it changes what the game is asked to do.
        self.enforce = bool(enforce)
        # The combat recovery state machine's thresholds. Configurable per run
        # because the default ratio is unreachable against the local mobs.
        self.combat_config = combat_config
        self.packets = []
        self.cursor = 0
        self.session_id = None
        self.incremental = None
        self.incremental_cursor = 0
        self.state = None
        self.target = None
        self.current_position = None
        # The bridge's own view of where the character is. The server never
        # broadcasts the mover's own position (docs/88), so the observed
        # position stays at the login point for the whole session. The bridge
        # does track it and returns it as submittedPosition after every path,
        # so that reply is the only authoritative position available.
        self.submitted_position = None
        self.observed_position = None
        self.surface_solver = None
        self.current_map_id = None
        self.character_geometry = None
        self.swim_depth = None
        self.eye_height = None
        self.control_state = {}
        self.transfer_pending = False
        self.mirror_timers = {}
        self.mirror_timer_safety = None
        self._last_new_world_seq = 0
        self._bound_profile_key = None
        self._map_change_settle_until = 0.0
        self.allow_swim = False
        self.fall_state = None
        self.on_transport = False
        self.run_speed = None
        self.walk_speed = None
        self._last_speed_event_seq = 0
        self.last_solved_endpoint = None
        self.last_solved_had_fall = False
        self.last_solved_points = []
        self.session_start_position = None
        self.approach_confirmation = None
        # The route actually submitted to reach the target, kept so the escape
        # branch can reverse it (docs/118: passive waiting does not end a
        # hostile that keeps hitting).
        self.outbound_route = []
        self.outbound_origin = None
        # The escape route is planned once per target and shared: the combat
        # state machine and the exit branch must see the SAME route, or the
        # decision the state machine records and the decision the executor
        # carries out can drift apart.
        self._escape_route = None
        self._escape_route_target = None
        self.position_context = PositionContext()
        self.connection_evidence = ConnectionEvidence()
        self.start_position = None
        self.retreat_points = []
        self._sample_wall = time.monotonic()
        self.session = None
        self.result = {'status': 'INCOMPLETE', 'gateway': None,
                       'scope': 'pure-network task unit over Docker bridge', 'operations': []}
        self.logpath = root / f"results/pure_network/agent_wow_bridge_{run_id}.log"
        self.checkpoint_path = root / f"results/pure_network/agent_wow_bridge_{run_id}.checkpoint.packets.json"
        self.trace_path = root / f"results/pure_network/agent_wow_bridge_{run_id}.packets.json"
        self.activity = ActivityRecorder(root / f'results/pure_network/activity_{run_id}')

    # --- transport -------------------------------------------------------
    @timed_operation('rpc_wait', lambda method, params: {'method': method,
                     'scope': 'transport response wait; payload excluded'})
    def rpc(self, method, params):
        request = urllib.request.Request("http://127.0.0.1:18086/rpc", data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=35) as response:
            return json.load(response)

    def stream_now(self):
        if not self.packets:
            return 0
        estimate = self.packets[-1]['monotonic_ms'] + (time.monotonic() - self._sample_wall) * 1000
        self._stream_high_water = max(getattr(self, '_stream_high_water', 0), estimate)
        return self._stream_high_water

    def _root_support_proof(self, request):
        """Confirm dry contact or a short unobstructed vertical column at rooted XYZ."""
        solver = getattr(self, 'surface_solver', None)
        if not request or not solver or getattr(self, 'on_transport', False):
            return None
        map_id = int(request.get('mapId', 0))
        seq = int(request.get('sequence', 0))
        xyz = request.get('xyz') or []
        if (not 0 < seq <= self.cursor or len(xyz) != 3 or not all(map(math.isfinite, xyz))
                or self.current_map_id != map_id or solver.map_id != map_id
                or not solver.surface.terrain or not solver.surface.vmap):
            return None
        sample = solver.surface.sample_batch([tuple(xyz)])[0]
        if sample.ground_z is not None and .5 < xyz[2]-sample.ground_z < 3.5:
            floor = sample.ground_z
            base = (*xyz[:2],floor)
            hit = solver.surface.sample_batch([base])[0]
            if (hit.source=='map' and hit.water_depth==0 and abs(hit.z-floor)<=.005
                    and 0<=hit.slope_deg<=solver.max_climb_slope_deg
                    and (sample.vmap_z is None or sample.vmap_z < floor)
                    and solver.surface.line_of_sight(base,xyz,eye_height=.01,target_height=0,use_cache=False) is True):
                return dict(sequence=str(seq),mapId=map_id,xyz=xyz,floorZ=floor,verticalClear=True)
            return None
        if (sample.source not in ('map','vmap') or sample.water_depth != 0
                or not 0 <= sample.slope_deg <= solver.max_climb_slope_deg
                or not abs(sample.z - xyz[2]) <= .005):
            return None
        return dict(sequence=str(seq), mapId=map_id, xyz=xyz, floorZ=sample.z)

    def defer_checkpoint(self):
        """Context manager suppressing non-forced packet checkpoint disk I/O during latency-sensitive dispatch."""
        backend = self
        class _DeferCheckpoint:
            def __enter__(self):
                backend._checkpoint_defer_depth = int(getattr(backend, '_checkpoint_defer_depth', 0)) + 1
                return backend
            def __exit__(self, exc_type, exc, tb):
                backend._checkpoint_defer_depth = max(0, int(getattr(backend, '_checkpoint_defer_depth', 0)) - 1)
                return False
        return _DeferCheckpoint()

    def write_checkpoint(self, *, force=False, now=None):
        """Write live packet checkpoint, throttled by checkpoint_interval_seconds unless forced."""
        path = getattr(self, 'checkpoint_path', None)
        if path is None:
            return False
        if not force and int(getattr(self, '_checkpoint_defer_depth', 0)) > 0:
            return False
        wall = time.monotonic() if now is None else float(now)
        interval = float(getattr(self, 'checkpoint_interval_seconds', 5.0))
        last_wall = getattr(self, '_last_checkpoint_wall', None)
        if not force and last_wall is not None and interval > 0 and (wall - last_wall) < interval:
            return False
        packets = getattr(self, 'packets', None)
        if packets is None:
            return False
        if force and not packets and not path.parent.is_dir():
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            'schema': 1, 'session_id': getattr(self, 'session_id', None),
            'self_guid': getattr(self, 'self_guid', '9'), 'capture_complete': False,
            'scope': 'live checkpoint; prefix only', 'packets': packets,
        }))
        self._last_checkpoint_wall = wall
        self._checkpoint_cursor = getattr(self, 'cursor', len(packets))
        return True

    @timed_operation('receive_decode_checkpoint')
    def drain(self):
        process_evidence = session_process_evidence(self.session)
        settled_unroot = None
        cursor_before_poll = self.cursor
        caught_up = False
        try:
            for _ in range(32):
                params = {'after': str(self.cursor), 'limit': 128}
                proof = self._root_support_proof(getattr(self, '_root_support_request', None))
                if proof is not None:
                    params['support'] = proof
                reply = self.rpc('bridge.poll', params)
                if 'error' in reply:
                    raise RuntimeError('bridge poll failed; cached world state is unusable')
                body = reply['result']
                if body.get('gap'):
                    raise RuntimeError('capture gap')
                if self.session_id and body['sessionId'] != self.session_id:
                    raise RuntimeError('session mismatch')
                self.session_id = body['sessionId']
                self._root_support_request = body.get('rootedAt')
                if body.get('settledUnroot'):
                    settled_unroot = (int(body['settledUnroot']), body['settledXyz'])
                for packet in body.get('packets', []):
                    sequence = int(packet['sequence'])
                    if sequence != self.cursor + 1:
                        raise RuntimeError('sequence gap')
                    self.packets.append({'sequence': sequence, 'monotonic_ms': packet.get('monotonicMs', 0), 'opcode': packet['opcode'], 'payload_base64': packet.get('payload', '')})
                    self.cursor = sequence
                if self.cursor >= int(body.get('lastSequence', 0)):
                    caught_up = True
                    break
            if not caught_up:
                raise RuntimeError('receive queue not caught up; cached world state is unusable')
            process_evidence = session_process_evidence(self.session)
            if self.incremental is None:
                self.incremental = IncrementalWorld(self.session_id, self.self_guid)
            decoded = self.incremental.apply(self.packets[self.incremental_cursor:])
            if not hasattr(self, 'connection_evidence'):
                self.connection_evidence = ConnectionEvidence()
            self.connection_evidence.update(
                self.session_id, self.packets[self.incremental_cursor:])
            self.incremental_cursor = len(self.packets)
            if decoded['errors']:
                raise RuntimeError('world state decode error: ' + str(decoded['errors']))
        except Exception:
            try:
                self.write_checkpoint(force=True)
            except Exception:
                pass
            raise
        poll_wall = time.monotonic()
        if self.cursor != cursor_before_poll:
            self._sample_wall = poll_wall
        self.last_poll_evidence = {
            'polled_at_monotonic': poll_wall,
            'cursor_before': cursor_before_poll, 'cursor_after': self.cursor,
            'new_packets': self.cursor - cursor_before_poll,
            'session_process': process_evidence,
            'caught_up': caught_up,
            'scope': 'bridge poll completed; cached self fields may be unchanged'}
        decoded['transport_poll'] = dict(self.last_poll_evidence)
        self.write_checkpoint(force=False, now=poll_wall)
        self.state = decoded
        if decoded.get('login'):
            if getattr(self, 'current_map_id', None) is None and decoded['login'].get('map') is not None:
                self.current_map_id = int(decoded['login']['map'])
            self.position_context.update(decoded, self.self_guid, time.monotonic())
            if self.session_start_position is None:
                self.session_start_position = decoded['login']['position_xyzo'][:3]
        if decoded.get('self'):
            observed = decoded['self'].get('movement', {}).get('position_xyzo')
            self.observed_position = observed[:3] if observed else None
            me_dec = decoded['self']
            if isinstance(me_dec.get('run_speed'), (int, float)) and 0.1 <= float(me_dec['run_speed']) <= 30.0:
                self.run_speed = float(me_dec['run_speed'])
            if isinstance(me_dec.get('walk_speed'), (int, float)) and 0.1 <= float(me_dec['walk_speed']) <= 30.0:
                self.walk_speed = float(me_dec['walk_speed'])
        last_sp_seq = int(getattr(self, '_last_speed_event_seq', 0))
        for ev in (decoded.get('event_log') or []):
            ev_seq = int(ev.get('sequence') or 0)
            if ev_seq <= last_sp_seq:
                continue
            if ev.get('kind') == 'force_run_speed_change' and ev.get('speed') is not None:
                if not ev.get('guid') or str(ev.get('guid')) == str(self.self_guid):
                    self.run_speed = float(ev['speed'])
                    last_sp_seq = ev_seq
            elif ev.get('opcode') == 0x2da and ev.get('speed') is not None:
                if not ev.get('guid') or str(ev.get('guid')) == str(self.self_guid):
                    self.walk_speed = float(ev['speed'])
                    last_sp_seq = ev_seq
        self._last_speed_event_seq = last_sp_seq
        # Sync Python-side submitted_position with server-driven self 0x0DD splines (Charge/Intercept).
        last_m_seq = getattr(self, '_last_self_motion_seq', 0)
        for m in (decoded.get('motions') or []):
            seq = int(m.get('source_sequence') or 0)
            if str(m.get('guid') or '') == str(self.self_guid) and seq > last_m_seq:
                path_xyz = m.get('path_xyz') or []
                dest = path_xyz[-1] if path_xyz else m.get('start_xyz')
                if dest and len(dest) >= 3:
                    self.submitted_position = [float(dest[0]), float(dest[1]), float(dest[2])]
                    last_m_seq = seq
        self._last_self_motion_seq = last_m_seq
        # Sync observed_position & submitted_position on MSG_MOVE_TELEPORT_ACK (0x0C7).
        last_tp_seq = int(getattr(self, '_last_teleport_event_seq', 0))
        latest_teleport = None
        for ev in (decoded.get('event_log') or []):
            ev_seq = int(ev.get('sequence') or 0)
            if ev_seq <= last_tp_seq:
                continue
            if ev.get('kind') == 'teleport_ack' and ev.get('position_xyzo'):
                if not ev.get('guid') or str(ev.get('guid')) == str(self.self_guid):
                    tp_xyz = [float(v) for v in ev['position_xyzo'][:3]]
                    latest_teleport = (tp_xyz, ev.get('movement_flags'))
                    last_tp_seq = ev_seq
        self._last_teleport_event_seq = last_tp_seq
        # P1-5: Handle SMSG_NEW_WORLD (0x03E) cross-map transfers: sync map/pos, reset fall/cache, rebuild solver.
        self.transfer_pending = bool(decoded.get('transfer_pending', False))
        last_nw_seq = int(getattr(self, '_last_new_world_seq', 0))
        for ev in (decoded.get('event_log') or []):
            ev_seq = int(ev.get('sequence') or 0)
            if ev_seq <= last_nw_seq:
                continue
            if ev.get('kind') == 'new_world' and 'local_xyzo' in ev:
                self.on_transport = True
                self.current_map_id = int(ev['map'])
                self.current_position = self.submitted_position = self.observed_position = None
                self.fall_state = None
                last_nw_seq = ev_seq
            elif ev.get('kind') in ('new_world','transport_arrival') and ev.get('position_xyzo') is not None and ev.get('map') is not None:
                self.on_transport = ev.get('kind') == 'transport_arrival'
                self.handle_new_world(int(ev['map']), ev['position_xyzo'], settle=True)
                last_nw_seq = ev_seq
        self._last_new_world_seq = last_nw_seq
        if latest_teleport and last_tp_seq > last_nw_seq:
            tp_xyz, tp_flags = latest_teleport
            self.observed_position = list(tp_xyz)
            self.submitted_position = list(tp_xyz)
            self.fall_state = None
            if tp_flags is not None:
                self.on_transport = bool(tp_flags & 0x200)
        # P1-2 & P1-3 & P1-4: Sync race/gender DBC geometry, loss-of-control flags, and mirror timers.
        me_cur = decoded.get('self')
        if isinstance(me_cur, dict):
            self.control_state = dict(me_cur.get('control_state') or {})
            prof_key = (
                me_cur.get('race_id'),
                me_cur.get('gender'),
                me_cur.get('display_id'),
                me_cur.get('native_display_id'),
                round(float(me_cur.get('scale_x', 1.0) or 1.0), 4),
            )
            if prof_key != getattr(self, '_bound_profile_key', None):
                from agent_wow_surface import bind_character_profile_from_state
                bound = bind_character_profile_from_state(self, decoded)
                if bound is not None:
                    self._bound_profile_key = prof_key
        else:
            self.control_state = {}
        self.mirror_timers = dict(decoded.get('mirror_timers') or {})
        from agent_wow_worldstate import mirror_timer_safety_status
        self.mirror_timer_safety = mirror_timer_safety_status(
            decoded,
            self.stream_now() if getattr(self, 'packets', None) else None,
        )
        # On SMSG_FORCE_MOVE_UNROOT (0x0EA), if still floating mid-air, immediately free-fall straight down.
        last_ur_seq = int(getattr(self, '_last_unroot_event_seq', 0))
        unrooted_now = False
        for ev in (decoded.get('event_log') or []):
            ev_seq = int(ev.get('sequence') or 0)
            if ev_seq <= last_ur_seq:
                continue
            if ev.get('kind') == 'force_unroot':
                if not ev.get('guid') or str(ev.get('guid')) == str(self.self_guid):
                    unrooted_now = True
                    last_ur_seq = ev_seq
        self._last_unroot_event_seq = last_ur_seq
        if (settled_unroot and unrooted_now and settled_unroot[0]==last_ur_seq
                and last_ur_seq > max(last_nw_seq,last_tp_seq)):
            xyz = settled_unroot[1]
            if len(xyz)!=3 or not all(map(math.isfinite,xyz)):
                raise RuntimeError('invalid vertical release endpoint')
            self.submitted_position = list(xyz)
            self.fall_state = None
            unrooted_now = False  # already settled by the Bridge; never replay the fall
        # A confirmed flying hover survives root removal (Asq air01 #829).
        # CAN_FLY alone is not proof of flight. Never resume a superseded fall.
        if (unrooted_now and not body.get('flightHover') and not self.transfer_pending and not getattr(self,'on_transport',False)
                and not self.control_state.get('rooted') and not self.control_state.get('client_control_disabled')
                and last_ur_seq > max(last_nw_seq,last_tp_seq)
                and not getattr(self, '_settling_unroot_fall', False)):
            solver = getattr(self, 'surface_solver', None)
            cur = self.submitted_position or self.observed_position
            if solver is not None and hasattr(solver, 'surface') and hasattr(solver, 'solve_fall_segment') and cur and len(cur) >= 3:
                try:
                    sample = solver.surface.sample_batch([(float(cur[0]), float(cur[1]), float(cur[2]))])[0]
                    support_z, _src = solver._surface_contact_z(sample, float(cur[2]), float(cur[2]), float(cur[2]))
                    if sample.liquid_z is not None and (sample.water_depth or 0.0) >= float(getattr(solver, 'swim_submersion', 1.55)):
                        support_z = max(float(support_z), float(sample.liquid_z) - float(getattr(solver, 'swim_submersion', 1.55)))
                    if float(cur[2]) - float(support_z) > 0.5:
                        self._settling_unroot_fall = True
                        try:
                            start_xyz = [float(cur[0]), float(cur[1]), float(cur[2])]
                            target_xyz = [float(cur[0]), float(cur[1]), float(support_z)]
                            steps, end_fstate, _ev = solver.solve_fall_segment(
                                start_xyz,
                                target_xyz,
                                xy_speed=0.0,
                                initial_vz=0.0,
                                allow_swim=True,
                            )
                            vpts = [{'x': st['x'], 'y': st['y'], 'z': st['z']} for st in steps]
                            vswim = [bool(st.get('swim')) for st in steps]
                            vfall = [bool(st.get('falling')) for st in steps]
                            from agent_wow_surface import chunk_solved_path
                            subchunks = chunk_solved_path(
                                vpts,
                                origin=start_xyz,
                                swim_flags=vswim,
                                fall_flags=vfall,
                                target_length=50.0,
                            )
                            offset = 0
                            for sc_pts, sc_swim, sc_fall, _, _ in subchunks:
                                arc = steps[offset:offset+len(sc_pts)]
                                offset += len(sc_pts)
                                sc_params = {'points': sc_pts, 'run': True}
                                if any(sc_swim):
                                    sc_params['swimSegments'] = sc_swim
                                if any(sc_fall):
                                    sc_params['fallSegments'] = sc_fall
                                    sc_params['fallStepMs'] = [s['step_ms'] for s in arc]
                                    sc_params['fallZspeeds'] = [-s['vz'] if s['falling'] else 0.0 for s in arc]
                                rep = self.rpc('bridge.follow_path', sc_params)
                                if 'error' in rep:
                                    break
                                sub_p = (rep.get('result') or {}).get('submittedPosition')
                                if sub_p is not None:
                                    self.submitted_position = [float(sub_p[0]), float(sub_p[1]), float(sub_p[2])]
                            self.fall_state = end_fstate
                        finally:
                            self._settling_unroot_fall = False
                except Exception:
                    pass
        return decoded

    @timed_operation('build_and_login')
    def open(self):
        self.result['gateway'] = relay_gateway()
        ensure_bridge_module()
        self.session = LiveSession(self.run_id, char_guid=self.self_guid).start()
        for _ in range(12):
            page = self.rpc('bridge.poll', {'after': str(self.cursor), 'limit': 4})
            if 'error' in page:
                raise RuntimeError(str(page['error']))
            body = page['result']
            if body.get('gap'):
                raise RuntimeError('bridge history gap')
            self.session_id = body['sessionId']
            for packet in body.get('packets', []):
                sequence = int(packet['sequence'])
                if sequence != self.cursor + 1:
                    raise RuntimeError('sequence gap')
                self.packets.append({'sequence': sequence, 'monotonic_ms': packet.get('monotonicMs', 0), 'opcode': packet['opcode'], 'payload_base64': packet.get('payload', '')})
                self.cursor = sequence
            self.result['operations'].append({'cursor': self.cursor, 'last_sequence': body.get('lastSequence'), 'page_count': len(body.get('packets', []))})
            time.sleep(.25)
        self.state = self.drain()
        # Allow newly spawned character and observer clients to settle before
        # issuing the first movement packet (eliminates first-leg slope stutter).
        try:
            settle_s = float(os.environ.get('AGENT_WOW_POST_LOGIN_SETTLE_SEC', '2.0'))
        except ValueError:
            settle_s = 2.0
        if settle_s > 0.0:
            time.sleep(min(settle_s, 5.0))
            self.state = self.drain()
        # The bridge starts tracking the character at the login point; until
        # it reports a submitted position, that is the character.
        if self.submitted_position is None:
            self.submitted_position = list(self.state['login']['position_xyzo'][:3])
        if self.surface_solver is None:
            from agent_wow_surface import create_default_motion_solver
            map_id = int(((self.state or {}).get('login') or {}).get('map', 1))
            self.surface_solver = self._build_surface_solver(map_id, self.state)
            self.current_map_id = int(map_id)
            from agent_wow_surface import bind_character_profile_from_state
            bind_character_profile_from_state(self, self.state)
        return self

    def _build_surface_solver(self, map_id, state=None):
        from agent_wow_surface import (
            create_default_motion_solver,
            extract_character_profile_from_state,
        )
        prof_kwargs = extract_character_profile_from_state(state if state is not None else getattr(self, 'state', None)) or {}
        return create_default_motion_solver(int(map_id), mmaps_dir=MMAPS, **prof_kwargs)

    def ensure_surface_solver_for_map(self, map_id):
        """Ensure self.surface_solver matches map_id; close & rebuild cleanly on map switch."""
        target_map = int(map_id)
        self.current_map_id = target_map
        from agent_wow_surface import bind_character_profile_from_state, get_surface_solver
        cur_solver = get_surface_solver(self)
        if cur_solver is not None and hasattr(cur_solver, 'surface'):
            if int(getattr(cur_solver.surface, 'map_id', target_map)) == target_map:
                return cur_solver
            try:
                if callable(getattr(cur_solver.surface, 'close', None)):
                    cur_solver.surface.close()
            except Exception:
                pass
        self.surface_solver = self._build_surface_solver(target_map, getattr(self, 'state', None))
        bind_character_profile_from_state(self, getattr(self, 'state', None))
        return self.surface_solver

    def handle_new_world(self, map_id, position_xyzo, *, settle=True):
        """Synchronize cross-map teleport (SMSG_NEW_WORLD 0x03E): clear old map state & switch solver."""
        new_map = int(map_id)
        prev_map = getattr(self, 'current_map_id', None)
        pos3 = [float(v) for v in position_xyzo[:3]]
        self.current_map_id = new_map
        self.observed_position = list(pos3)
        self.submitted_position = list(pos3)
        self.current_position = list(pos3)
        self.fall_state = None
        self.last_solved_endpoint = None
        self.last_solved_had_fall = False
        self.last_solved_points = []
        self.outbound_route = []
        self.outbound_origin = None
        self._escape_route = None
        self._escape_route_target = None
        self.transfer_pending = False
        self.mirror_timers = {}
        self.mirror_timer_safety = None
        from agent_wow_surface import get_surface_solver
        cur_solver = get_surface_solver(self)
        if cur_solver is not None and hasattr(cur_solver, 'surface'):
            if int(getattr(cur_solver.surface, 'map_id', new_map)) != new_map:
                self.ensure_surface_solver_for_map(new_map)
            elif callable(getattr(cur_solver.surface, 'clear_los_cache', None)):
                cur_solver.surface.clear_los_cache()
        elif prev_map is not None and prev_map != new_map:
            self.surface_solver = self._build_surface_solver(new_map, getattr(self, 'state', None))
        if settle:
            try:
                settle_s = float(os.environ.get('AGENT_WOW_POST_TELEPORT_SETTLE_SEC', '2.0'))
            except ValueError:
                settle_s = 2.0
            if settle_s > 0.0:
                self._map_change_settle_until = time.monotonic() + min(settle_s, 5.0)
        return {'map': new_map, 'position': list(pos3), 'map_changed': prev_map != new_map}

    def close(self, force=False):
        """Close the session. Refuses to tear down a living in-combat character.

        A character that is still flagged in combat keeps being attacked by
        the server after the client is gone, and it dies there: the 2026-11-01
        runs cs002 and esc003 both ended that way. The refusal is a hard
        constraint, not a convention, so a caller that forgets to resolve the
        combat state cannot kill the character by accident.

        An UNKNOWN combat state is refused for the same reason: the character
        may still be in a fight, and the server keeps hitting it after the
        client is gone. Tearing the session down on "I do not know" is the
        same failure as tearing it down in combat.

        ``force=True`` is the explicit escape hatch and is recorded.
        """
        in_combat = None
        if self.state:
            me = self.state.get('self') or {}
            in_combat = me.get('in_combat')
            alive = (me.get('health') or 0) > 0 and not me.get('ghost')
        else:
            alive = False
        if alive and in_combat is True and not force:
            self.result['close_refused'] = ('character is alive and still in combat; '
                                            'refusing to tear down the session')
            self._write_trace(capture_complete=False)
            raise RuntimeError('refusing to close: character is alive and still in combat')
        if alive and in_combat is None and not force:
            self.result['close_refused'] = ('character is alive and the combat state is '
                                            'unknown; refusing to tear down the session')
            self._write_trace(capture_complete=False)
            raise RuntimeError('refusing to close: character is alive and the combat state is unknown')
        if force and alive and in_combat is True:
            self.result['close_forced_in_combat'] = True
        if force and alive and in_combat is None:
            self.result['close_forced_unknown_combat'] = True
        if self.session:
            self.session.close()
        self._write_trace(capture_complete=self.result.get('status') == 'PASS')

    def _write_trace(self, capture_complete):
        try:
            self.write_checkpoint(force=True)
        except Exception:
            pass
        trace = {'schema': 1, 'session_id': self.session_id, 'self_guid': self.self_guid,
                 'capture_complete': capture_complete,
                 'scope': 'bridge packets polled before logout; not entire session', 'packets': self.packets}
        self.trace_path.write_text(json.dumps(trace, indent=2) + '\n')

    # --- contract surface ------------------------------------------------
    def read_connection_evidence(self):
        """Explicit optional read; does not start a session or authorize actions."""
        result = query_core_evidence(self.rpc, self.self_guid,
                                     expected_session=getattr(self, 'core_session_identity', None),
                                     previous_sample_ms=getattr(self, 'core_sample_ms', None))
        if (result.get('session_id') and result.get('reason') in (
                'recent_matched_pong', 'no_valid_pong_observed',
                'expired_or_invalid_pong')):
            self.core_session_identity = result['session_id']
            self.core_sample_ms = result.get('remote_sample_ms')
        return result

    def acquire_attacker(self):
        from agent_wow_attackers import bind_single_attacker
        return bind_single_attacker(self)

    def observe(self):
        state = self.drain()
        me = state['self']
        totals = {}
        for obj in state['visible_objects']:
            if obj.get('type_id') in (1, 2) and obj.get('owner_guid') == self.self_guid:
                key = str(obj['entry'])
                totals[key] = totals.get(key, 0) + obj['stack_count']
        self.observed_position = me['movement']['position_xyzo'][:3]
        if self.current_position is None:
            self.current_position = list(self.observed_position)
        # The tracked target's live health, refreshed on every observation:
        # the target snapshot taken at select time goes stale, and a stale
        # value cannot distinguish "the hostile died" from "the hostile is
        # still hitting" (2026-11-01 esc008).
        live_target_health = None
        live_target_max_health = None
        if self.target is not None:
            live = next((o for o in state['visible_objects']
                         if o['guid'] == self.target['guid']), None)
            if live is not None:
                live_target_health = live.get('health')
                live_target_max_health = live.get('max_health')
        return Observation(backend='pure-network', character=self.self_guid, session_id=self.session_id or '',
                           sequence=me.get('last_seq', 0), sampled_at=time.time(),
                           map_id=state['login']['map'], position=list(self.observed_position),
                           health=me['health'],
                           health_transmitted=me.get('health_transmitted', True),
                           max_health=me['max_health'], ghost=me['ghost'],
                           in_combat=me['in_combat'], level=me['level'], quest_log=me['quest_log'],
                           item_totals=totals, available=tuple(sorted(state.keys())),
                            context={'target': self.target and {'guid': self.target['guid'], 'entry': self.target['entry'], 'health': self.target['health']},
                                      'transport_poll': dict(getattr(self, 'last_poll_evidence', {})),
                                      'connection_evidence': self.connection_evidence.view(),
                                      'combat_flag_evidence': {
                                          'sequence': me.get('combat_flag_sequence'),
                                          'packet_ms': me.get('combat_flag_packet_ms'),
                                          'scope': 'last transmitted field 59; not refreshed by polling'},
                                     'target_health': live_target_health,
                                     'target_max_health': live_target_max_health,
                                     'position_evidence': {
                                         'source': 'last server object movement update',
                                         'movement_sequence': movement_sequence(state, self.self_guid),
                                         'current_position_confirmed': False,
                                         'submitted_position': self.current_position,
                                          'submitted_position_semantics': 'local movement submission, not server acknowledgement'},
                                      'position_model': self.position_context.view(time.monotonic()),
                                     'login_position': state['login']['position_xyzo'][:3]})

    def execute(self, action, timeout=None):
        handler = getattr(self, f'_do_{action.kind}', None)
        if handler is None:
            return {'error': f'unsupported action kind: {action.kind}'}
        return handler(action.params, timeout or action.timeout)

    # --- action handlers -------------------------------------------------
    def _do_require_alive(self, params, timeout):
        return {}

    def _do_select_target(self, params, timeout):
        state = self.state or self.drain()
        start = state['self']['movement']['position_xyzo'][:3]
        entry = params['entry']
        max_level = params.get('max_level', 3)
        choices = [o for o in state['visible_objects']
                   if o.get('type_id') == 3 and o['entry'] == entry and o.get('health', 0) > 0
                   and o['level'] <= max_level]
        if not choices:
            return {'error': f'no visible {entry} at level<={max_level} with health'}
        target = min(choices, key=lambda o: math.dist(start[:3], estimated_position(o, self.stream_now())[0]))
        self.target = target
        self.start_position = start
        return {'target': {'guid': target['guid'], 'entry': target['entry'], 'health': target['health'],
                           'level': target['level'], 'position_source': estimated_position(target, self.stream_now())[1]}}

    @timed_operation('navigation_query', lambda start, destination: {
        'start': list(start)[:3], 'destination': list(destination)[:3]})
    def _nav(self, start, destination):
        map_id = str(((self.state or {}).get('login') or {}).get('map', 1))
        args = [str(NAV), MMAPS, map_id, *map(str, list(start)[:3]), *map(str, list(destination)[:3])]
        run = subprocess.run(args, capture_output=True, text=True, timeout=10)
        if run.returncode:
            raise RuntimeError('nav path unavailable: ' + run.stderr)
        return json.loads(run.stdout)

    @staticmethod
    def _densify(route, start, step=3, vertical=2, slope_tolerance=None):
        points = []
        previous = list(start)
        previous_route = list(start)
        for end in route['waypoints']:
            if slope_tolerance is None:
                if previous_route[2] - end[2] > 5:
                    # A sharp drop means the route runs over a ledge; the character
                    # would fall instead of walking the path.
                    raise RuntimeError('route drops more than 5 yards; refusing cliff path')
            else:
                # The drop is judged by the slope, not by the raw height: a
                # cliff is a drop that is steep over a short distance, while a
                # long ramp is walkable. The 5 yard rule refuses both, which
                # stranded the travel on a plateau 8 yards above the corridor
                # (2026-11-01 travel3101a/travel3101b: "no walkable leg
                # towards the goal" while the navmesh had a path). A drop is
                # only a cliff when it is BOTH more than 5 yards AND steeper
                # than the tolerance: the ramp the character came up has a
                # 4.35 yard step, which the 5 yard rule already allows.
                horizontal = math.dist(previous_route[:2], end[:2])
                drop = previous_route[2] - end[2]
                if drop > 5.0 and drop > slope_tolerance * horizontal:
                    raise RuntimeError('route drops too steeply; refusing cliff path')
            previous_route = list(end)
            distance = math.dist(previous, end)
            if distance < .02:
                continue
            count = max(1, math.ceil(distance / step), math.ceil(abs(end[2] - previous[2]) / vertical))
            origin = previous
            for index in range(1, count + 1):
                point = [origin[j] + (end[j] - origin[j]) * index / count for j in range(3)]
                points.append(dict(zip(('x', 'y', 'z'), point)))
                previous = point
        return points

    @timed_operation('movement_submission', lambda points, run=False, contact_stop=False, **_kw: {
        'points': len(points), 'run': run, 'actual_motion_confirmed': False})
    def _send_path(self, points, run=False, contact_stop=False, *,
                   pre_solved=False, swim_segments=None, fall_segments=None,
                   end_fall_state=None, fall_step_ms=None, fall_zspeeds=None):
        '''Send densified points in bridge-sized chunks without cutting mid-fall.'''
        from agent_wow_surface import (
            chunk_solved_path,
            get_surface_solver,
            gravity_enabled_by_env,
            movement_control_block_reason,
            resolve_move_speed,
            swim_safety_guard,
        )
        settle_until = float(getattr(self, '_map_change_settle_until', 0.0) or 0.0)
        if settle_until > 0.0:
            rem_settle = settle_until - time.monotonic()
            if rem_settle > 0.0:
                time.sleep(min(rem_settle, 5.0))
            self._map_change_settle_until = 0.0
        ctrl_block = movement_control_block_reason(self)
        if ctrl_block is not None:
            return [], f'control_blocked: {ctrl_block}'
        cur_map = getattr(self, 'current_map_id', None)
        solver = get_surface_solver(self)
        if (
            isinstance(cur_map, int)
            and solver is not None
            and hasattr(solver, 'surface')
            and int(getattr(solver.surface, 'map_id', cur_map)) != cur_map
        ):
            self.ensure_surface_solver_for_map(cur_map)
            solver = get_surface_solver(self)
        raw_origin = (
            getattr(self, 'submitted_position', None)
            or getattr(self, 'current_position', None)
            or getattr(self, 'observed_position', None)
        )
        origin = list(raw_origin[:3]) if raw_origin is not None else None
        swim_flags = list(swim_segments) if swim_segments is not None else None
        fall_flags = list(fall_segments) if fall_segments is not None else None
        if pre_solved:
            if end_fall_state is not None:
                self.fall_state = end_fall_state
        elif solver is not None and points:
            solve_origin = list((origin or [points[0]['x'], points[0]['y'], points[0]['z']])[:3])
            solved = solver.solve_path(
                solve_origin, points,
                allow_swim=bool(getattr(self, 'allow_swim', False)),
                enable_gravity=gravity_enabled_by_env(),
                run_speed=resolve_move_speed(self, run=bool(run)),
                fall_state=getattr(self, 'fall_state', None),
                on_transport=bool(getattr(self, 'on_transport', False)),
            )
            self.fall_state = solved.end_fall_state
            points = solved.points
            swim_flags = list(solved.swim_segments)
            fall_flags = list(solved.fall_segments)
            fall_step_ms = solved.fall_step_ms
            fall_zspeeds = solved.fall_zspeeds
        if any(values and len(values) != len(points) for values in (fall_step_ms, fall_zspeeds)):
            return [], 'fall metadata does not match path length'
        self.last_solved_points = list(points)
        self.last_solved_had_fall = bool(fall_flags and any(fall_flags))
        self.last_solved_endpoint = (
            [float(points[-1]['x']), float(points[-1]['y']), float(points[-1]['z'])]
            if points else None
        )
        if swim_flags and any(swim_flags):
            guard = swim_safety_guard(self, points, swim_flags, origin=origin)
            if not guard['allow']:
                return [], f"mirror_timer_safety_abort: {','.join(guard['reasons'])}"
        chunks = chunk_solved_path(
            points,
            origin=origin,
            swim_flags=swim_flags,
            fall_flags=fall_flags,
            target_length=(7.0 if contact_stop else 30.0),
        )
        replies = []
        offset = 0
        for points_chunk, swim_chunk, fall_chunk, chunk_len2d, chunk_len3d in chunks:
            span = slice(offset, offset+len(points_chunk))
            offset = span.stop
            has_fall = bool(fall_chunk and any(fall_chunk))
            if (chunk_len3d if has_fall else chunk_len2d) < 0.05:
                continue
            rpc_params = {'points': points_chunk, 'run': run}
            if swim_chunk and any(swim_chunk):
                rpc_params['swimSegments'] = swim_chunk
            if has_fall:
                rpc_params['fallSegments'] = fall_chunk
                if fall_step_ms:
                    rpc_params['fallStepMs'] = fall_step_ms[span]
                if fall_zspeeds:
                    rpc_params['fallZspeeds'] = fall_zspeeds[span]
            reply = self.rpc('bridge.follow_path', rpc_params)
            replies.append(reply)
            if 'error' in reply:
                message = reply['error'].get('message', 'path rejected')
                return replies, f'path rejected: {message}'
            submitted = reply.get('result', {}).get('submittedPosition')
            if submitted is not None:
                self.submitted_position = list(submitted[:3])
                self.position_context.submitted(submitted, self.cursor,
                                                f'{self.run_id}:path:{time.monotonic_ns()}', time.monotonic())
                callback=getattr(self,'on_accepted_path',None)
                if callback is not None:
                    # Bind the accepted prefix BEFORE drain can raise/observe
                    # combat. A successful RPC cannot be lost to a poll error.
                    callback(points_chunk,reply,list(submitted[:3]))
            # A bridge-sized movement RPC may take several seconds. Consume
            # its incoming stream before sending the next chunk, rather than
            # walking an entire long route with a bounded queue unread.
            state = self.drain()
            post_ctrl = movement_control_block_reason(self)
            if post_ctrl is not None:
                return replies, f'control_blocked: {post_ctrl}'
            if contact_stop and (state['self'].get('in_combat') is True
                                 or state['self'].get('ghost')
                                 or state['self'].get('health', 0) < state['self'].get('max_health', 0)*.7):
                return replies, None
        return replies, None

    def escape_route(self, refresh=False, stale_distance=8.0):
        """The escape route away from the tracked target, or None.

        Planned once per target and cached: the navmesh query is a
        subprocess call, and both the combat state machine and the exit
        branch must see the same answer.

        The cache is dropped when the character has moved away from where the
        route starts: the route's first waypoint has to be within the
        bridge's segment limit of where the character actually is, or the
        bridge rejects the whole path ("segment exceeds 15 yards"). That
        happened on 2026-11-01 (b2_u1): the route was planned before the
        fight moved the character, and the retreat was rejected, so the
        character stood in combat until it died.
        """
        if self.target is None:
            return None
        guid = self.target.get('guid')
        if not refresh and self._escape_route_target == guid and self._escape_route is not None:
            here = list((self.submitted_position or self.current_position
                         or self.observed_position or [])[:3])
            origin = self._escape_route.get('origin') or []
            if here and len(origin) >= 3 and math.dist(here, list(origin)[:3]) > stale_distance:
                refresh = True
            else:
                return self._escape_route
        try:
            route = self.plan_escape_route()
        except Exception:  # noqa: BLE001 - a failed plan means "no route"
            route = None
        self._escape_route = route
        self._escape_route_target = guid
        return route

    def plan_escape_route(self, min_distance=ESCAPE_MIN_DISTANCE_YARDS, candidates=12):
        """Plan a navmesh route that ends well away from the tracked hostile.

        Measured on 2026-11-01 (esc010): reversing the outbound approach route
        is not an escape. The approach had only walked about 6 yards, so the
        character stayed inside the hostile's aggro range and was killed. The
        escape needs distance, so the destination is placed away from the
        hostile and snapped onto the navmesh by the same tool the approach
        uses. The navmesh keeps the walk on walkable ground instead of
        inventing a straight line (docs/51).

        The route starts where the BRIDGE thinks the character is: the server
        never broadcasts the mover's own position (docs/88), so the observed
        position stays at the login point for the whole session. On
        2026-11-01 (esc014) the route was planned from that stale point, its
        first waypoint was 87 yards from the character, and the bridge
        rejected the path ("segment exceeds 15 yards"). The bridge returns
        its own tracked position as submittedPosition after every path, and
        that is the anchor used here.

        A single direction is not enough: on 2026-11-01 (esc013) the ground
        directly away from the hostile dropped over a cliff, and the walk was
        refused. The directions are therefore fanned out around the away
        direction, and the first walkable route wins.

        Returns None when no route can be planned.
        """
        if self.target is None:
            return None
        current = list((self.submitted_position or self.current_position
                        or self.observed_position) or [])
        if len(current) < 3:
            current = list(self.state['login']['position_xyzo'][:3])
        try:
            hostile_position = estimated_position(self.target, self.stream_now())[0]
        except Exception:  # noqa: BLE001 - without the hostile, no direction
            return None
        distance = math.dist(current[:3], hostile_position[:3])
        if distance < 1e-6:
            return None
        # The escape has to break the LEASH, and the leash is measured from the
        # hostile's HOME position (Creature::CanCreatureAttack compares
        # against m_homePosition), not from where the hostile is now. The
        # home position is the static movement.position_xyzo, which the world
        # state never rewrites, so it is the reliable anchor for the escape.
        home = list((self.target.get('movement') or {}).get('position_xyzo') or [])[:3]
        if len(home) < 3:
            home = list(hostile_position[:3])
        # Straight away from the hostile is the preferred bearing; the fan
        # around it exists because that bearing can be a cliff.
        base = math.atan2(current[1] - home[1], current[0] - home[0])
        errors = []
        # A known safe anchor has a measured terrain height. Fan endpoints
        # inherit the hostile's Z, which may be far above/below terrain 165
        # yards away and correctly fail the endpoint projection gate.
        # Most recent observed-clear route endpoints are relative refuges,
        # not permanent safety guarantees. Replan and enforce escape distance.
        history = getattr(self, 'relative_safe_history', [])
        relative = [row['position'] for row in reversed(history)
                    if row.get('in_combat') is False and time.time()-row['sampled_at'] <= 900]
        # A quiet patrol endpoint is not a verified refuge: refresh can populate
        # it again. Try explicit recovery anchors first, nearest within that class.
        explicit = list(getattr(self, 'escape_safe_anchors', []))
        anchors = (sorted(explicit, key=lambda anchor: math.dist(current[:3], list(anchor)[:3]))
                   + sorted(relative, key=lambda anchor: math.dist(current[:3], list(anchor)[:3])))
        options = []
        for anchor in anchors:
            if math.dist(list(anchor)[:3], home[:3]) < min_distance:
                continue
            try:
                raw = self._nav(current[:3], anchor)
                surface = raw.get('surface_samples') or raw['waypoints']
                points = self._densify({**raw, 'waypoints': surface}, current,
                                       slope_tolerance=SLOPE_TOLERANCE)
                if not points:
                    continue
                end = [points[-1][k] for k in ('x','y','z')]
                if math.dist(end, list(anchor)[:3]) > 1 or math.dist(end, home[:3]) < min_distance:
                    continue
                length = sum(math.dist([a['x'], a['y'], a['z']], [b['x'], b['y'], b['z']])
                             for a, b in zip(points, points[1:]))
                route = {'points': points, 'origin': current[:3],
                         'safe_anchor': list(anchor),
                         'anchor_kind': 'relative' if anchor in relative else 'explicit',
                         'hostile_home': home, 'planned_distance': min_distance,
                         'route_length_yards': round(length, 3),
                         'source': ('ground route to recently observed clear endpoint'
                                    if anchor in relative else
                                    'ground route to independently verified safe anchor')}
                options.append((length, route))
                if length <= ESCAPE_MAX_ANCHOR_YARDS:
                    # A verified anchor that is close enough is used as is: no
                    # further navigation is spent on alternatives.
                    route['rejected_directions'] = errors
                    return route
            except RuntimeError as exc:
                errors.append(str(exc))
        for index in range(candidates):
            bearing = base + (0.0 if index == 0 else
                              math.copysign(((index + 1) // 2) * math.radians(30), index))
            # The destination is placed far enough from the hostile's SPAWN
            # that the gap to the hostile's CURRENT position clears the
            # visibility range. The leash radius is not the escape distance:
            # the leash check is skipped while the mob is in melee range (it
            # refreshes itself on every attack tick), so only clearing the
            # visibility range makes a chasing mob let go.
            reach = max(min_distance, LEASH_RADIUS_YARDS + 10.0)
            destination = [home[0] + math.cos(bearing) * reach,
                           home[1] + math.sin(bearing) * reach,
                           home[2]]
            try:
                raw = self._nav(current[:3], destination)
                points = self._densify(raw, current, slope_tolerance=SLOPE_TOLERANCE)
            except RuntimeError as exc:
                errors.append(str(exc))
                continue
            if not points:
                continue
            end = points[-1]
            end_distance = math.dist([end['x'], end['y'], end['z']], home[:3])
            if end_distance < min_distance:
                continue
            length = sum(math.dist([a['x'], a['y'], a['z']], [b['x'], b['y'], b['z']])
                         for a, b in zip(points, points[1:]))
            options.append((length, {'points': [{'x': p['x'], 'y': p['y'], 'z': p['z']}
                                               for p in points],
                                     'origin': current,
                                     'hostile_home': [round(v, 3) for v in home],
                                     'source': 'navmesh route planned away from the hostile spawn',
                                     'planned_distance': round(min_distance, 3),
                                     'hostile_distance_at_plan': round(distance, 3),
                                     'bearing_degrees': round(math.degrees(bearing) % 360, 1),
                                     'end_distance_from_hostile_spawn': round(end_distance, 3),
                                     'destination': [round(c, 3) for c in destination]}))
        if not options:
            return None
        # Only a long walk to a distant anchor reached this point: prefer the
        # shortest route that still clears the hostile, and keep a verified
        # anchor ahead of an arbitrary fan direction.
        options.sort(key=lambda row: (0 if row[1].get('safe_anchor') is not None else 1,
                                      row[0]))
        chosen = options[0][1]
        chosen['route_length_yards'] = round(options[0][0], 3)
        chosen['rejected_directions'] = errors
        chosen['considered_routes'] = [{'length': round(length, 1),
                                        'source': route.get('source')} for length, route in options]
        return chosen

    def _do_approach(self, params, timeout, run=False):
        """Approach the live target and verify every landing.

        The submitted position is not trusted: after each path the server
        position is read back, because a route can cross a ledge and leave the
        character somewhere else than the request asked for.
        """
        if self.target is None:
            return {'error': 'no target selected'}
        # Freeze the session login point so "the character never moved" can be
        # distinguished from "the server moved the character" (reclaim, teleport
        # or a server-side position sync) in the motion check below.
        self.session_start_position = list((self.observed_position or self.current_position)[:3]) \
            or list(self.state['login']['position_xyzo'][:3])
        replies = []
        attempts = []
        source = 'unknown'
        for attempt in range(3):
            self.drain()
            live = next((o for o in self.state['visible_objects']
                         if o['guid'] == self.target['guid'] and o.get('health', 0) > 0), None)
            if live is None:
                return {'error': 'selected target no longer alive/visible', 'replies': replies}
            self.target = live
            if self.state['self'].get('in_combat') is True:
                return self._contact_gate()
            current = list((self.submitted_position or self.observed_position or self.current_position)[:3])
            target_position, source = estimated_position(self.target, self.stream_now())
            distance = math.dist(current, target_position)
            if distance <= 4:
                self.current_position = current
                return {'reached': True, 'distance': round(distance, 3), 'position_source': source,
                        'submitted_position': current, 'replies': replies, 'attempts': attempts,
                        'side_effect_applied': bool(replies)}
            try:
                points = self._densify(self._nav(current, target_position), current,
                                   slope_tolerance=SLOPE_TOLERANCE)
            except RuntimeError as exc:
                return {'error': f'attempt {attempt} nav failed: {exc}', 'replies': replies,
                        'submitted_position': current, 'attempts': attempts,
                        'side_effect_applied': bool(replies)}
            # Keep the outbound route: reversing it is the only geometrically
            # justified way to leave a hostile's reach (docs/51), and the
            # escape branch needs it.
            self.outbound_route = [{'x': p['x'], 'y': p['y'], 'z': p['z']} for p in points]
            self.outbound_origin = list(current)
            before_sequence = movement_sequence(self.state, self.self_guid)
            self.drain()
            if self.state['self'].get('in_combat') is True:
                return self._contact_gate()
            sent, failure = self._send_path(points, run=True, contact_stop=True)
            replies.extend(sent)
            if failure:
                return {'error': f'attempt {attempt} {failure}', 'replies': replies,
                        'submitted_position': current, 'attempts': attempts,
                        'side_effect_applied': bool(sent)}
            expected = sent[-1].get('result', {}).get('submittedPosition', current)[:3] if sent else current
            time.sleep(.5)
            self.drain()
            confirmation = landing_evidence(self.state, self.self_guid, before_sequence, expected)
            if self.state['self'].get('in_combat') is True:
                contact = self._contact_gate()
                return {**contact, 'reached': contact.get('ready', False),
                        'replies': replies, 'attempts': attempts,
                        'side_effect_applied': bool(sent)}
            landed = list((self.submitted_position or self.observed_position)[:3])
            deviation = math.dist(landed, expected)
            # The server excludes the mover's own session from movement
            # broadcasts, so a fresh in-session position echo is not expected.
            # Movement is instead evidenced by the character coherently
            # reaching a submitted endpoint: the observation moved away from
            # this session's login and now sits on the submitted path. Only a
            # character that never left its login point (no motion at all) is
            # an unconfirmed side effect.
            motion_this_session = (self.session_start_position is not None
                                   and math.dist(self.session_start_position, landed) > 3)
            if sent and not self.submitted_position and not confirmation['confirmed'] and not motion_this_session:
                return {'reached': False, 'position_confirmation': confirmation,
                        'replies': replies, 'attempts': attempts,
                        'side_effect_applied': True,
                        'reason': 'no new self movement evidence; do not replan from cached login position'}
            if deviation <= 3:
                # The server never echoes the mover's own position in this
                # session, so the only in-session signal that a movement chunk
                # landed is that the character is still coherently where it was
                # sent. Record the submitted endpoint; it becomes a server
                # boundary only after a fresh-session login confirms it.
                self.approach_confirmation = {
                    'confirmed': False, 'submitted_position': list(expected),
                    'chunk_deviation': round(deviation, 3),
                    'session_start_position': list(self.session_start_position or []),
                    'scope': 'session-scoped movement submission; not an in-session server position acknowledgement'}
            attempts.append({'attempt': attempt, 'expected': expected, 'landed': landed,
                             'deviation': round(deviation, 3), 'chunks': len(sent),
                             'target_position': target_position})
            self.current_position = landed
            if deviation > 3:
                # The character did not land where it was sent; replan from
                # where it actually is instead of trusting the request.
                continue
            final_distance = math.dist(landed, estimated_position(self.target, self.stream_now())[0])
            if final_distance <= 5:
                return {'reached': True, 'distance': round(final_distance, 3), 'position_source': source,
                        'submitted_position': landed, 'replies': replies, 'attempts': attempts,
                        'approach_confirmation': self.approach_confirmation,
                        'side_effect_applied': bool(replies)}
        distance = math.dist(self.current_position, estimated_position(self.target, self.stream_now())[0])
        return {'reached': distance <= 5, 'distance': round(distance, 3), 'position_source': source,
                'submitted_position': list(self.current_position), 'replies': replies, 'attempts': attempts,
                'approach_confirmation': self.approach_confirmation,
                'side_effect_applied': bool(replies)}

    def _reapproach(self):
        """Walk to the target again after it stepped out of melee range.

        A roaming caster (entry 3101) steps back as the character closes, so
        the fight can never finish if the character stays where it is. The
        walk is bounded by the fight's own budget and by the number of
        attempts, and the reference moves with the character.
        """
        closed = self._close_distance({})
        if closed.get('error') or closed.get('skipped') == 'already within reach':
            return {'moved': False, 'detail': closed}
        reference = list((self.submitted_position or self.current_position
                          or self.observed_position or [])[:3])
        return {'moved': True, 'reference': reference, 'detail': closed}

    def _refresh_target(self):
        """Replace the tracked target with its live object.

        ``select_target`` stores the object as it was then. The world state
        REPLACES objects on every update, so the stored one keeps its old
        motion and the position estimate extrapolates from a stale path: on
        2026-11-01 (b8_u1) two measurements of the same instant differed by
        8.4 yards, and the fight refused to start because the target
        "reached" 8.88 yards while the character was standing on it.
        """
        if self.target is None:
            return None
        try:
            state = self.drain()
        except Exception:  # noqa: BLE001 - keep the old object if the drain fails
            return self.target
        live = next((o for o in state.get('visible_objects', [])
                     if o.get('guid') == self.target.get('guid')), None)
        if live is not None:
            self.target = live
        return self.target

    def _close_distance(self, params, attempts=3, max_range=5.0, target_position=None):
        """Walk to the target until it is within melee range.

        The combat controller only fights within reach, and a roaming caster
        keeps stepping back, so a single walk is not enough: the distance has
        to be re-measured and the walk repeated. The attempts are bounded -
        the same "at most three re-plans for a moving target" rule as
        docs/43 - and the fight's own budget bounds the rest.

        ``target_position`` is the shared snapshot: it is used for the first
        measurement so that the approach and the fight judge the same
        instant.
        """
        if self.target is None:
            return {'error': 'no target'}
        me = self.drain()['self']
        if me.get('in_combat') is True:
            return self._contact_gate()
        from agent_wow_combat_control import estimated_position
        walks = []
        for attempt in range(attempts):
            self._refresh_target()
            if self.state['self'].get('in_combat') is True:
                return self._contact_gate()
            # The caller snapshot predates refresh (and possibly navigation).
            try:
                position = list(estimated_position(self.target, self.stream_now())[0][:3])
            except Exception:  # noqa: BLE001
                return {'error': 'target position unknown'}
            here = list((self.submitted_position or self.current_position
                         or self.observed_position or self.start_position)[:3])
            if not here:
                return {'error': 'the character position is unknown'}
            distance = math.dist(here, position)
            # An estimate that looks close is not the same as being able to
            # reach it: the target may be on another level with no line of
            # sight (docs/72 rule 1 - three dimensional position, same level
            # reachability and line of sight must be judged separately, and
            # an XY distance must never authorise an attack).
            # b16_u1 measured 1.64 yards and the attack never landed, because
            # nothing ever checked that the point was walkable from here.
            reachable = self._nav(here, position)
            # Navigation is a blocking subprocess. Its destination and the
            # distance above are not a current contact measurement afterward.
            self._refresh_target()
            if self.state['self'].get('in_combat') is True:
                return self._contact_gate()
            try:
                position = list(estimated_position(self.target, self.stream_now())[0][:3])
            except Exception:
                return {'error': 'target position unknown after navigation'}
            here = list((self.submitted_position or self.current_position
                         or self.observed_position or self.start_position)[:3])
            distance = math.dist(here, position)
            waypoints = (reachable or {}).get('waypoints') or []
            if waypoints:
                landing = list(waypoints[-1][:3])
                on_surface = math.dist(here, landing)
            else:
                landing = None
                on_surface = None
            if (on_surface is not None and on_surface <= max_range
                    and distance <= max_range and math.dist(landing, position) <= 1):
                contact = self._contact_gate(seconds=0)
                if contact.get('ready'):
                    return {'skipped': 'already within reach',
                            'distance': contact['contact']['distance'],
                            'nav_distance': round(on_surface, 2),
                            'contact_gate': contact, 'walks': walks}
            result = self._do_approach({}, params.get('approach_timeout', 90))
            walks.append({'attempt': attempt + 1,
                          'distance_before': round(distance, 2),
                          'nav_distance': (round(on_surface, 2)
                                          if on_surface is not None else None),
                          'reached': result.get('reached'),
                          'reason': result.get('reason'),
                          'error': result.get('error')})
            if result.get('error'):
                break
            if self.drain()['self'].get('in_combat') is True:
                return result
            # _do_approach already submitted a surface-validated walk. Do not
            # run another full navigation query merely to confirm its landing:
            # that delay let roaming targets leave range before dispatch.
            contact = self._contact_gate(seconds=0)
            if contact.get('ready'):
                return {**result, 'reached': True, 'walks': walks,
                        'distance': contact['contact']['distance'],
                        'contact_gate': contact}
        try:
            target_position = estimated_position(self.target, self.stream_now())[0]
            here = list((self.submitted_position or self.current_position
                         or self.observed_position or self.start_position)[:3])
            final = round(math.dist(here, list(target_position)[:3]), 2)
        except Exception:  # noqa: BLE001
            final = None
        return {'walked': True, 'walks': walks, 'distance_after': final,
                'nav_distance': None}

    def _contact_gate(self, seconds=3.0, attacker_check=None, min_health_ratio=0.7):
        """Reconcile identity and motion before contact; never chase in combat."""
        from agent_wow_attackers import active_attackers
        deadline = time.monotonic() + seconds
        samples = []
        while True:
            state = self.drain()
            me = state['self']
            guid = self.target['guid']
            live = next((o for o in state.get('visible_objects', []) if o['guid'] == guid), None)
            attackers = active_attackers(state, self.self_guid)
            reason = None
            if not live or live.get('health', 0) <= 0:
                reason = 'target missing or dead'
            elif me.get('ghost') or me.get('health', 0) <= 0 or me.get('health', 0) < me.get('max_health', 0)*min_health_ratio:
                reason = 'unsafe contact health'
            elif me.get('in_combat') is True and not (
                    attacker_check(state, guid) if attacker_check else [o['guid'] for o in attackers] == [guid]):
                reason = 'attacker identity mismatch; reconcile'
            if reason:
                return {'ready': False, 'reason': reason, 'target_guid': guid, 'samples': samples}
            self.target = live
            now = self.stream_now()
            position, source = estimated_position(live, now)
            here = list((self.submitted_position or self.current_position or self.observed_position)[:3])
            distance = math.dist(here, position)
            motion = live.get('server_motion') or {}
            age = now - motion.get('received_monotonic_ms', now)
            fresh = (not motion or (0 <= age <= motion.get('duration_ms', 0) + 1000
                                       and not source.startswith('unsupported')))
            poll = state.get('transport_poll') or {}
            # A completed linear spline holds at its endpoint until replaced.
            # Polling does not make it new motion; record this narrower settled
            # endpoint case explicitly, with caught-up transport and bounded age.
            settled_endpoint = (source in ('linear endpoint estimate', 'server stop')
                                and 0 <= age <= 30000 and poll.get('caught_up') is True
                                and isinstance(poll.get('polled_at_monotonic'), (int,float))
                                and 0 <= time.monotonic()-poll['polled_at_monotonic'] <= 1
                                and me.get('in_combat') is False)
            # A freshly received same-GUID melee result proves current contact,
            # independently of an old completed chase spline. Keep the spatial
            # <=5 check; a bystander or old hit cannot authorize dispatch.
            packet_times = {p['sequence']:p.get('monotonic_ms',0) for p in self.packets[-256:]}
            melee_sequence = max((e['sequence'] for e in state.get('event_log', [])[-128:]
                               if e.get('kind') == 'attacker_state'
                               and (e.get('attack') or {}).get('attacker_guid') == guid
                               and (e.get('attack') or {}).get('target_guid') == self.self_guid
                               and e.get('sequence') in packet_times
                               # s1's same-GUID swings were 2022--2231ms apart.
                               # One second rejects genuine contact between
                               # normal swings; retain identity and <=5yd gates.
                               and 0 <= now-packet_times[e['sequence']] <= 3000), default=None)
            recent_melee = melee_sequence is not None
            fresh = fresh or settled_endpoint or recent_melee
            sample = {'target_guid': guid, 'monotonic_ms': now,
                      'motion_sequence': motion.get('source_sequence'),
                      'target_position': position, 'reference_position': here,
                       'position_source': source, 'distance': distance, 'fresh': fresh,
                       'settled_endpoint': settled_endpoint,
                       'recent_same_guid_melee':recent_melee,
                       'melee_sequence':melee_sequence,
                      'attackers': [o['guid'] for o in attackers]}
            samples.append(sample)
            if fresh and distance <= 5:
                return {'ready': True, 'contact': sample, 'samples': samples}
            # Only a fresh directed path towards us justifies a brief wait.
            approaching = (fresh and motion.get('facing_guid') == self.self_guid
                           and motion.get('path_xyz')
                           and math.dist(here, motion['path_xyz'][-1]) < distance)
            if not approaching or time.monotonic() >= deadline:
                return {'ready': False, 'reason': 'contact stale or not approaching; reconcile',
                        'target_guid': guid, 'samples': samples}
            time.sleep(.1)

    def _await_engagement(self, timeout=10.0, poll_interval=0.3):
        """Wait for the hostile to engage, instead of chasing it.

        A hostile that detects the character walks over: its detection distance
        is 20 yards (Creature::m_detectionDistance). So the reliable way to
        get into melee range is to walk into its range and let it come, not
        to follow it. The engagement flag is the server's own signal, which
        makes it far more trustworthy than a position estimate - and it is
        exactly the signal that distinguishes "we are in melee range and
        hitting it" (b12_u2: in_combat true for 77 of 78 samples, the target
        fell to 8) from "our attack never landed" (b13_u1: in_combat never
        true, the target never lost health).

        This keeps the combat controller's contract intact: the fight still
        only starts within melee range.
        """
        deadline = time.monotonic() + timeout
        waited = 0.0
        while time.monotonic() < deadline:
            state = self.drain()
            me = state.get('self') or {}
            waited = round(timeout - (deadline - time.monotonic()), 3)
            if me.get('in_combat') is True:
                return {'engaged': True, 'waited_s': waited}
            time.sleep(poll_interval)
        return {'engaged': False, 'waited_s': waited}

    @timed_operation('combat_and_approach')
    def _do_fight(self, params, timeout):
        if self.target is None:
            return {'error': 'no target selected'}
        reference = self.submitted_position or self.current_position or self.observed_position or self.start_position
        # The escape route is planned once and shared: the state machine's
        # request_escape decision and the exit branch's retreat have to be
        # about the SAME route. The route is planned away from the tracked
        # target, so the plan is refreshed when the target changes.
        # Long planning belongs to the safe selection phase. An engaged unit
        # uses the already prepared full route, without a new nav subprocess.
        state = self.drain()
        if state['self'].get('in_combat') is True:
            route = self._escape_route or getattr(self, 'travel_return_route', None)
        else:
            route = self.escape_route()
        # ONE snapshot of the target's position, used by both the approach and
        # the fight's own range check. The estimate is extrapolated over time
        # and moves between two measurements of the same instant, which made
        # the approach see 0.16 yards and the fight see more than 5 (2026-11-01
        # b7_u1). One measurement, used twice.
        snapshot = None
        try:
            from agent_wow_combat_control import estimated_position
            self._refresh_target()
            snapshot = list(estimated_position(self.target, self.stream_now())[0][:3])
        except Exception:  # noqa: BLE001 - the fight will measure it itself
            snapshot = None
        # A target that is not in melee range cannot be fought: the combat
        # controller only faces and attacks within reach, and it reports
        # 'target_left_melee' beyond that. The hunt targets (entry 3101) are
        # roaming casters, so a fresh landing can be well out of reach even
        # though the target is visible.
        #
        # The fight action therefore closes the distance itself. It does not
        # need the movement to be confirmed: the action's own postcondition
        # (the target died and the quest counter advanced) proves the whole
        # thing. What the approach cannot do is be a separate plan step,
        # because its postcondition (a confirmed landing) is unobservable in
        # this session (docs/55, docs/88) and the plan would stop there.
        phase = {'outcome': 'preconditions_not_met', 'start_sent_once': False,
                 'observations': [], 'stop': {}}
        closed = {}
        engagement = {'engaged': False, 'waited_s': 0.0}
        attempts = []
        for attempt in range(max(1, int(params.get('attack_attempts', 3)))):
            closed = self._close_distance(params, target_position=snapshot)
            if closed.get('error'):
                break
            # The reference is read AFTER the walk: the fight measures the
            # distance to the target from here, and a reference captured before
            # the walk still points at the old position, which put the target
            # "out of reach" and stopped the fight (2026-11-01 huntG).
            reference = self.submitted_position or self.current_position or self.observed_position or self.start_position
            # Wait for the hostile to walk over before fighting: the contract
            # only starts a fight within reach, and the hostile comes when
            # it detects the character. Chasing it is what the contract refuses.
            # Do not spend an engagement sleep after a fresh legal approach:
            # a roaming target can leave before the later dispatch (ex).
            immediate_contact = self._contact_gate(seconds=0)
            if immediate_contact.get('ready'):
                engagement = {'engaged': self.state['self'].get('in_combat') is True,
                              'waited_s': 0.0, 'contact_ready_without_wait': True}
            else:
                engagement = self._await_engagement(timeout=params.get('engage_timeout', 10.0))
            # The range check may use a NAV-VERIFIED distance instead of the
            # raw estimate: the estimate of a roaming target moved between
            # 9.5, 9.62 and 2.43 yards within a few seconds
            # (2026-11-01 b21_u1), so gating on it is unreliable. The
            # nav-verified distance is the target's position on the
            # walkable surface, which is what "in reach" means.
            try:
                from agent_wow_combat_control import estimated_position
                self._refresh_target()
                snapshot = list(estimated_position(self.target, self.stream_now())[0][:3])
            except Exception:  # noqa: BLE001 - the fight will measure it itself
                snapshot = None
            contact = immediate_contact if immediate_contact.get('ready') else self._contact_gate()
            closed['contact_gate'] = contact
            if not contact.get('ready'):
                break
            snapshot = contact['contact']['target_position']
            reference = contact['contact']['reference_position']
            phase, _observed = fight(self.rpc, self.drain, self.target['guid'], list(reference)[:3],
                                     self.stream_now, budget=params.get('budget', 35),
                                     advisory=self.advisory, enforce=self.enforce,
                                     config=self.combat_config,
                                      escape_path_planned=bool(route),
                                      target_position=snapshot,
                                      start_range=5.0,
                                      contact_evidence=contact['contact'])
            rows = phase.get('observations') or []
            # Did the attack actually land? The server's own answer: the
            # target's health and the engagement flag. An attack that never
            # lands costs nothing (2026-11-01 b20_u1/b21_u1: the character
            # stayed at full health), so the character walks closer and tries
            # again rather than ending the attempt.
            healths = [r.get('target_health') for r in rows if r.get('target_health') is not None]
            engaged = any(r.get('in_combat') is True for r in rows)
            landed = bool(healths) and healths[-1] < healths[0]
            attempts.append({'attempt': attempt + 1,
                             'outcome': phase.get('outcome'),
                             'nav_distance': closed.get('nav_distance'),
                             'distance': closed.get('distance'),
                             'target_hp': (healths[0], healths[-1]) if healths else None,
                             'engaged': engaged, 'landed': landed})
            if phase.get('outcome') == 'target_dead' or engaged or landed:
                break


        result = {'outcome': phase['outcome'], 'phase': phase,
                'side_effect_applied': bool(phase.get('start_sent_once')),
                'approach': closed,
                'attempts': attempts,
                'engagement': engagement,
                'escape_path_planned': bool(route),
                 'reference_position': list(reference)[:3]}
        if (phase['outcome'] == 'preconditions_not_met'
                and not phase.get('start_sent_once')
                and self.drain()['self'].get('in_combat') is True):
            # Contact is not legal melee range. Do not chase or spend a
            # passive window waiting at full health while already engaged.
            from agent_wow_exit_recovery import resolve_combat_before_exit
            recovery = resolve_combat_before_exit(self, passive_seconds=0,
                                                  finish_budget_seconds=0)
            result['precondition_recovery'] = {
                k: v for k, v in recovery.items() if k not in ('final', 'retreat')}
            retreat = recovery.get('retreat') or {}
            result['precondition_recovery']['retreat'] = {
                k: retreat.get(k) for k in ('outcome', 'chunks_sent', 'route_length', 'samples')}
            result['precondition_recovery']['retreat']['route_selection'] = {
                k: (retreat.get('route') or {}).get(k)
                for k in ('source', 'origin', 'safe_anchor', 'full_escape_distance')}
        return result

    def _do_recover_combat(self, params, timeout):
        """Resolve an unresolved combat as an explicit, recorded action.

        The recovery is a branch of its own, not a step that happens to sit
        after the fight in a plan: a fight that ends with the combat
        unresolved stops the plan, and the recovery still has to run. It is
        dispatched here so the evidence shows it as an executed action.

        The decision follows the shared ending rule (agent_wow_combat_state_
        machine.choose_combat_ending): stop the character's own attack, then
        kill a nearly dead target or leave the hostile's reach - and never
        idle while a hostile keeps hitting (2026-11-01 esc008, esc010,
        esc013, esc014).
        """
        from agent_wow_exit_recovery import resolve_combat_before_exit
        observation = self.observe()
        if observation.in_combat is None:
            # The combat state is unknown, which is not the same as "no
            # combat". Reporting a clearance here would let the caller treat
            # an unresolved state as a finished one.
            return {'combat_cleared': False, 'reason': 'combat_state_unknown',
                    'ending': None}
        if observation.in_combat is False:
            # Nothing to recover. The absence of a side effect here is not a
            # failed dispatch: the action had no work to do. Claiming
            # "no side effect applied" would read as a failure.
            return {'combat_cleared': True, 'reason': 'not_in_combat',
                    'ending': None}
        recovery = resolve_combat_before_exit(
            self, budget_seconds=params.get('budget', 60),
            poll_interval=params.get('poll_interval', 0.5),
            min_health=params.get('min_health', 25))
        retreat = recovery.get('retreat') or {}
        return {'combat_cleared': recovery['combat_cleared'],
                'ending': recovery.get('ending'),
                'cleared_reason': recovery.get('cleared_reason'),
                'requests': recovery.get('requests'),
                'actions': recovery.get('actions'),
                'reason': recovery.get('reason'),
                'retreat_outcome': retreat.get('outcome'),
                'fallback_outcome': (recovery.get('fallback') or {}).get('outcome'),
                # The bridge's own refusal has to be in the evidence: without
                # it "retreat_movement_rejected" says nothing about which of
                # the bridge's path limits was broken (2026-11-01 b29_u1 and
                # b36_u1: the escape route of 195..208 yards was planned and
                # then refused, and the reason was nowhere in the report).
                'retreat_rejection': retreat.get('rejection'),
                'retreat_chunks_sent': retreat.get('chunks_sent'),
                'retreat_path_source': retreat.get('path_source'),
                # The leash verdict, from the ACTUAL landing point: whether the
                # character really got beyond the leash radius from the
                # hostile's spawn, and whether the wait covered the leash
                # timer. Without these, "the escape did not clear the combat"
                # says nothing about which condition failed (2026-11-01 b12_u2).
                'leash_verdict': {key: retreat.get(key) for key in (
                    'actual_end', 'actual_end_distance_from_hostile_spawn',
                    'beyond_leash_radius', 'leash_radius_yards',
                    'leash_timer_seconds', 'waited_past_leash_timer',
                    'wait_seconds', 'route_length') if key in retreat},
                'elapsed_s': recovery.get('elapsed_s'),
                'side_effect_applied': True}

    @timed_operation('loot_confirmation')
    def _do_loot(self, params, timeout):
        if self.target is None:
            return {'error': 'no target selected'}
        deadline = time.monotonic() + min(30, max(0, float(timeout or 0)))
        if time.monotonic() >= deadline:
            return {'reason': 'loot action budget exhausted before open',
                    'side_effect_applied': False}
        guid = self.target['guid']
        # Capture the cursor BEFORE dispatch. A reply can race the RPC return;
        # sampling afterwards would discard the new loot response as "old".
        open_sequence = self.cursor
        try:
            opened = self.rpc('bridge.open_loot', {'guid': guid})
        except Exception as exc:
            return {'loot_open_error': f'{type(exc).__name__}: {exc}',
                    'side_effect_applied': True}
        if 'error' in opened:
            return {'loot_open': opened, 'side_effect_applied': True}
        open_deadline = min(deadline, time.monotonic() + 5)
        loot = None
        while time.monotonic() < open_deadline:
            observed = self.drain()
            replies = [e['loot'] for e in observed['event_log']
                       if e.get('opcode') == 0x160 and e.get('sequence', 0) > open_sequence
                       and e.get('loot', {}).get('guid') == guid]
            if replies:
                loot = replies[-1]
                break
            time.sleep(.1)
        if loot is None:
            return {'loot_open': opened, 'reason': 'loot response missing',
                    'side_effect_applied': True}
        takes = []
        pushes = []
        inventory_before = {}
        for obj in self.state['visible_objects']:
            if obj.get('type_id') in (1, 2) and obj.get('owner_guid') == self.self_guid:
                entry = obj['entry']
                inventory_before[entry] = inventory_before.get(entry, 0) + obj['stack_count']
        for item in loot.get('items', []):
            if time.monotonic() >= deadline:
                return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                        'attempted_take_entries': [take['item']['entry'] for take in takes],
                        'side_effect_applied': True,
                        'reason': 'loot action budget exhausted before next take'}
            if self.cursor < open_sequence:
                return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                        'reason': 'capture cursor regressed; no take dispatched',
                        'side_effect_applied': True}
            if any(take['item']['entry'] == item['entry'] for take in takes):
                # Before another same-entry request, the preceding take needs
                # BOTH its matching push and a fresh removal of its own slot.
                # Otherwise a late push could be attributed to the next take.
                previous = next(t for t in reversed(takes)
                                if t['item']['entry'] == item['entry'])
                if not previous.get('slot_removed_sequence'):
                    return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                            'attempted_take_entries': [take['item']['entry'] for take in takes],
                            'side_effect_applied': True,
                            'reason': 'another loot slot has the same entry; slot attribution unavailable'}
            before_take = self.cursor
            try:
                reply = self.rpc('bridge.take_loot', {'slot': item['slot']})
            except Exception as exc:  # request may have reached the server
                return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                        'attempted_take_entries': [take['item']['entry'] for take in takes] + [item['entry']],
                        'side_effect_applied': True,
                        'take_error': f'{type(exc).__name__}: {exc}'}
            takes.append({'item': item, 'response': reply, 'before_sequence': before_take})
            time.sleep(min(.2, max(0, deadline - time.monotonic())))
            try:
                observed = self.drain()
            except Exception as exc:
                return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                        'attempted_take_entries': [take['item']['entry'] for take in takes],
                        'side_effect_applied': True,
                        'observation_error': f'{type(exc).__name__}: {exc}'}
            failures = [e for e in observed['event_log']
                        if e.get('opcode') == 0x112 and e['sequence'] > before_take]
            if failures:
                return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                        'attempted_take_entries': [take['item']['entry'] for take in takes],
                        'inventory_failure': failures[-1], 'side_effect_applied': True,
                        'reason': 'server rejected inventory change; no retry dispatched'}
            confirmed = item_pushes(observed, before_take, self.self_guid, item['entry'],
                                    inventory_before.get(item['entry'], 0))
            removed = [e['sequence'] for e in observed['event_log']
                       if e.get('opcode') == 0x162 and e['sequence'] > before_take
                       and e.get('loot', {}).get('slot_removed') == item['slot']]
            if removed:
                takes[-1]['slot_removed_sequence'] = max(removed)
            repeated_entry = sum(i['entry'] == item['entry']
                                 for i in loot.get('items', [])) > 1
            if repeated_entry:
                confirmed = [p for p in confirmed
                             if p['count'] == item.get('count', 1)]
            pushes.extend(confirmed)
            if confirmed:
                inventory_before[item['entry']] = max(p['inventory_count'] for p in confirmed)
            if 'error' in reply:
                return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                        'attempted_take_entries': [take['item']['entry'] for take in takes],
                        'side_effect_applied': True, 'reason': 'take reply failed; no further requests sent'}
            if not confirmed:
                # A delayed push could otherwise be attributed to a later
                # take of the same item. Keep this attempt unknown and never
                # send a second take or release on an unconfirmed effect.
                return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                        'attempted_take_entries': [take['item']['entry'] for take in takes],
                        'side_effect_applied': True,
                         'reason': 'take item push not observed; no further requests sent'}
            if repeated_entry and not removed:
                return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                        'attempted_take_entries': [take['item']['entry'] for take in takes],
                        'side_effect_applied': True,
                        'reason': 'another loot slot has the same entry; slot attribution unavailable'}
        if time.monotonic() >= deadline:
            return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                    'attempted_take_entries': [take['item']['entry'] for take in takes],
                    'side_effect_applied': True,
                    'reason': 'loot action budget exhausted before release'}
        try:
            released = self.rpc('bridge.release_loot', {'guid': guid})
        except Exception as exc:
            return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                    'attempted_take_entries': [take['item']['entry'] for take in takes],
                    'release_error': f'{type(exc).__name__}: {exc}',
                    'side_effect_applied': True}
        if 'error' in released:
            return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                    'attempted_take_entries': [take['item']['entry'] for take in takes],
                    'released': released, 'side_effect_applied': True}
        time.sleep(min(.2, max(0, deadline - time.monotonic())))
        try:
            self.drain()
        except Exception as exc:
            return {'loot': loot, 'takes': takes, 'confirmed_item_pushes': pushes,
                    'attempted_take_entries': [take['item']['entry'] for take in takes],
                    'released': released, 'observation_error': f'{type(exc).__name__}: {exc}',
                    'side_effect_applied': True}
        return {'loot': loot, 'takes': takes, 'released': released,
                'attempted_take_entries': [take['item']['entry'] for take in takes],
                'confirmed_item_pushes': pushes, 'side_effect_applied': True}

    def _do_settle(self, params, timeout):
        state = self.drain()
        if state['self']['in_combat'] is not True:
            return {'phases': [], 'safe_to_logout': True}
        outcome, _state = settle(self.rpc, self.drain, self.current_position or self.start_position,
                                 self.stream_now, advisory=self.advisory,
                                 enforce=self.enforce, config=self.combat_config)
        return {'phases': outcome['phases'], 'safe_to_logout': outcome['safe_to_logout']}

    def _do_logout(self, params, timeout):
        reply = self.rpc('session.logout', {})
        if 'error' in reply:
            return {'error': 'logout rejected', 'reply': reply}
        return {'status': reply.get('result', {}).get('status'), 'reply': reply}
