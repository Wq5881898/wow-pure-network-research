"""Bounded background writer for disposable live evidence snapshots."""
import json
import threading
import time
from pathlib import Path


def write_snapshot(path, payload):
    target = Path(path)
    temporary = target.with_name(target.name + '.writer.tmp')
    packets = payload.get('packets')
    if isinstance(packets, tuple):
        # Keep individual serialization calls small enough to avoid one long GIL hold.
        envelope = {k: v for k, v in payload.items() if k != 'packets'}
        with temporary.open('w', encoding='utf-8') as handle:
            handle.write(json.dumps(envelope, separators=(',', ':'))[:-1] + ',"packets":[')
            for offset in range(0, len(packets), 256):
                if offset:
                    handle.write(',')
                handle.write(json.dumps(packets[offset:offset + 256], separators=(',', ':'))[1:-1])
            handle.write(']}')
    else:
        temporary.write_text(json.dumps(payload, separators=(',', ':'), default=str), encoding='utf-8')
    for attempt in range(6):
        try:
            temporary.replace(target)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(.05)


class LatestEvidenceWriter:
    """One write in flight and one pending snapshot; submit never waits for disk."""

    def __init__(self, path, write=write_snapshot):
        self.path = Path(path)
        self.write = write
        self.condition = threading.Condition()
        self.pending = None
        self.closed = False
        self.generation = 0
        self.completed = 0
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def submit(self, snapshot):
        # The producer owns detaching all mutable data before submission.
        with self.condition:
            if self.closed:
                raise RuntimeError('evidence writer closed')
            self.generation += 1
            self.pending = (self.generation, snapshot)
            self.condition.notify()

    def _run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending is not None or self.closed)
                if self.pending is None:
                    return
                generation, snapshot = self.pending
                self.pending = None
            try:
                self.write(self.path, snapshot)
                error = None
            except Exception as exc:
                error = exc
            with self.condition:
                self.completed = generation
                self.error = error

    def close(self, timeout=30):
        """Drain the latest snapshot at a safe boundary before a final overwrite."""
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise RuntimeError('evidence writer close timed out')
        if self.completed != self.generation or self.error is not None:
            raise RuntimeError('latest evidence snapshot was not written') from self.error


class LiveTrialSnapshot:
    """Keep the live supervisor/monitor contract without copying the full report."""

    def __init__(self):
        self.units = []
        self.contact_index = 0
        self.distance_retries = 0
        self.stale_dispatches = 0

    def take(self, report):
        units = report.get('units') or []
        for unit in units[len(self.units):]:
            after = unit.get('after') or {}
            self.stale_dispatches += unit.get('result') in ('dispatch_contact_stale_precheck', 'dispatch_contact_stale_postcheck')
            self.units.append({**{k: unit[k] for k in ('result', 'terminal', 'started_at', 'finished_at') if k in unit},
                               'after': {k: after[k] for k in ('level', 'xp', 'health') if k in after}})
        contacts = report.get('contact_attempts') or []
        for contact in contacts[self.contact_index:]:
            self.distance_retries += contact.get('reason') == 'fresh distance exceeds 5'
        self.contact_index = len(contacts)
        snapshot = {k: report[k] for k in ('run', 'char_guid', 'stage_id', 'started', 'field_start',
                                          'field_end', 'field_stop', 'error', 'return_error') if k in report}
        snapshot.update(live_snapshot=True, units=tuple(self.units),
                        live_contact_retries_5yd=self.distance_retries,
                        live_stale_dispatches=self.stale_dispatches,
                        loot_summary={'bags_full': (report.get('loot_summary') or {}).get('bags_full')},
                        consumables_summary={'eats_confirmed': (report.get('consumables_summary') or {}).get('eats_confirmed')})
        return snapshot
