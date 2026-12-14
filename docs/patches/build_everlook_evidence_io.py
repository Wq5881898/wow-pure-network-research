"""Print an applyable patch for an offline checkout; never write to the runtime tree."""
import difflib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WRITER = 'scripts/agent_wow_evidence_writer.py'


def replace(source, before, after):
    if source.count(before) != 1:
        raise ValueError(f'Patch context changed: {before!r}')
    return source.replace(before, after, 1)


def session_source(source):
    return replace(source, "        path.parent.mkdir(parents=True, exist_ok=True)\n        path.write_text(json.dumps({\n"
                   "            'schema': 1, 'session_id': getattr(self, 'session_id', None),\n"
                   "            'self_guid': getattr(self, 'self_guid', '9'), 'capture_complete': False,\n"
                   "            'scope': 'live checkpoint; prefix only', 'packets': packets,\n        }))\n", '''        # Packet records are append-only scalars; detach the prefix, not its payloads.
        sink = getattr(self, 'live_checkpoint_writer', None)
        snapshot = {
            'schema': 1, 'session_id': getattr(self, 'session_id', None),
            'self_guid': getattr(self, 'self_guid', '9'), 'capture_complete': False,
            'scope': 'live checkpoint; prefix only', 'packets': tuple(packets) if sink is not None else packets,
        }
        if sink is not None:
            sink.submit(snapshot)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(snapshot))
''')


def worker_source(source):
    source = replace(source, 'from agent_wow_run_artifacts import validate_run_artifacts\n',
                     'from agent_wow_run_artifacts import validate_run_artifacts\n'
                     'from agent_wow_evidence_writer import LatestEvidenceWriter, LiveTrialSnapshot\n')
    source = replace(source, '''    last_report_save={'t':None}
    report_save_interval=float(P.get('report_save_interval_seconds',30.0))
    def save(*_, force=False):
        now_s=time.monotonic()
        if not force and last_report_save['t'] is not None and report_save_interval>0 and (now_s-last_report_save['t'])<report_save_interval:
            return False
        atomic_write_json(report, d)
        last_report_save['t']=time.monotonic()
        return True
''', '''    last_report_save={'t':None}
    report_save_interval=max(1.0,float(P.get('report_save_interval_seconds',30.0)))
    report_writer=LatestEvidenceWriter(report)
    packet_writer=LatestEvidenceWriter(b.checkpoint_path)
    b.live_checkpoint_writer=packet_writer
    live_trial=LiveTrialSnapshot()
    def save(*_, force=False):
        now_s=time.monotonic()
        if not force and last_report_save['t'] is not None and (now_s-last_report_save['t'])<report_save_interval:
            return False
        report_writer.submit(live_trial.take(d))
        last_report_save['t']=now_s
        return True
''')
    return replace(source, '''        finish_session(b,report=d,hold_ownership=True,checkpoint=save,finish_budget_seconds=0);d['finished']=time.time();save(force=True)
        try:
            record_trial_report(d,stage_id=P.get('stage_id'),char_guid=self_guid)
        except Exception as exc:
            d['ledger_error']=repr(exc);save(force=True)
''', '''        finish_session(b,report=d,hold_ownership=True,checkpoint=save,finish_budget_seconds=0)
        d['finished']=time.time()
        for name, writer in (('trial', report_writer), ('checkpoint', packet_writer)):
            try:
                writer.close()
            except RuntimeError as exc:
                d.setdefault('evidence_writer_errors', {})[name]=repr(exc)
        if report_writer.thread.is_alive():
            # Do not race a stalled live publication against the final report.
            # The supervisor will reject the resulting incomplete live snapshot.
            raise RuntimeError('cannot finalize while live report writer is still active')
        atomic_write_json(report, d)
        try:
            record_trial_report(d,stage_id=P.get('stage_id'),char_guid=self_guid)
        except Exception as exc:
            d['ledger_error']=repr(exc);atomic_write_json(report, d)
''')


def sources(root=ROOT):
    for path, transform in [('scripts/agent_wow_session.py', session_source),
                            ('scripts/agent_wow_rectangle_worker.py', worker_source)]:
        before = (root / path).read_text(encoding='utf-8')
        yield path, before, transform(before)
    yield WRITER, '', Path(__file__).with_name('agent_wow_evidence_writer.py').read_text(encoding='utf-8')


if __name__ == '__main__':
    import sys

    sys.stdout.reconfigure(encoding='utf-8', newline='\n')
    for path, before, after in sources():
        compile(after, path, 'exec')
        sys.stdout.writelines(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                                  fromfile=f'a/{path}' if before else '/dev/null', tofile=f'b/{path}'))
