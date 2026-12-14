"""Single-owner, offline-ready evidence storage; no game/session dependencies.

Events are explicit evidence, NEVER an entire backend/authentication state. All
public operations return Status (including open/recovery errors). On an uncertain
write the instance is blocked until reopened, avoiding accidental seq reuse.
The log is retained across snapshots. fsync is optional (default False); atomic
replace protects readers, but default success is not a power-loss guarantee.
"""
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def validate_evidence(value):
    """Reject unsafe envelopes recursively; do not silently redact evidence."""
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).lower().replace('-', '_')
            if (normalized in {'state', 'raw_state', 'session', 'auth', 'credentials',
                               'payload_base64', 'cookie', 'cookies'} or
                    any(word in normalized for word in
                        ('password', 'token', 'secret', 'session_key', 'auth_key'))):
                raise ValueError('unsafe evidence field')
            validate_evidence(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            validate_evidence(item)


@dataclass
class Status:
    ok: bool
    seq: int = 0
    bytes_written: int = 0
    error: str = ''
    warnings: list = field(default_factory=list)


class EvidenceJournal:
    """Use a unique existing directory per run; caller owns synchronization.

    Recovery accepts identical duplicate sequences, rejects conflicting duplicates
    and gaps. A snapshot is a complete event prefix, not a live game resume token.
    Missing/short log can be covered by a snapshot and is explicitly warned.
    Uncommitted final bytes (no LF) alone are recoverable; malformed LF-terminated
    records, even the last record, are corruption. No writes on failed recovery.
    """
    def __init__(self, directory, *, sync=False):
        self.directory = Path(directory)
        self.log = self.directory / 'events.jsonl'
        self.snapshot = self.directory / 'snapshot.json'
        self.heartbeat = self.directory / 'heartbeat.json'
        self.sync = sync
        self.events = []
        self.tail_bytes = 0
        self.valid_bytes = 0
        self.blocked = False
        self.status = self._recover()
        self.blocked = not self.status.ok

    def _recover(self):
        warnings = []
        try:
            if not self.directory.is_dir():
                raise ValueError('journal directory must already exist')
            prefix = []
            if self.snapshot.exists():
                snap = json.loads(self.snapshot.read_bytes())
                if (snap['schema'] != 1 or snap['sha256'] != digest(snap['events'])
                        or snap['last_seq'] != len(snap['events'])):
                    raise ValueError('invalid snapshot')
                prefix = snap['events']
            records = {}
            for event in prefix:
                self._check(event)
                if event['seq'] != len(records) + 1:
                    raise ValueError('snapshot sequence gap')
                records[event['seq']] = event
            raw = self.log.read_bytes() if self.log.exists() else b''
            self.valid_bytes = raw.rfind(b'\n') + 1
            self.tail_bytes = len(raw) - self.valid_bytes
            if self.tail_bytes:
                warnings.append('uncommitted_tail_bytes:%d' % self.tail_bytes)
            log_max = 0
            for line in raw[:self.valid_bytes].splitlines():
                event = json.loads(line)
                self._check(event)
                seq = event['seq']
                log_max = max(log_max, seq)
                if seq in records:
                    if event != records[seq]:
                        raise ValueError('conflicting duplicate sequence')
                    if seq > len(prefix):
                        warnings.append('identical_duplicate_seq:%d' % seq)
                elif seq != len(records) + 1:
                    raise ValueError('journal sequence gap')
                else:
                    records[seq] = event
            if len(prefix) > log_max:
                warnings.append('snapshot_covers_missing_log_prefix_or_tail')
            if self.heartbeat.exists():
                hb = json.loads(self.heartbeat.read_bytes())
                if hb['seq'] > len(records):
                    raise ValueError('heartbeat proves missing committed events')
            self.events = list(records.values())
            return Status(True, len(self.events), warnings=warnings)
        except Exception as exc:
            return Status(False, error=type(exc).__name__ + ': recovery failed',
                          warnings=warnings)

    @staticmethod
    def _check(event):
        if (set(event) != {'schema', 'seq', 'kind', 'evidence', 'sha256'} or
                event['schema'] != 1 or type(event['seq']) is not int or
                event['seq'] < 1 or not isinstance(event['kind'], str) or
                not isinstance(event['evidence'], dict)):
            raise ValueError('invalid event')
        body = {k: v for k, v in event.items() if k != 'sha256'}
        if event['sha256'] != digest(body):
            raise ValueError('event checksum mismatch')
        validate_evidence(event['evidence'])

    def _atomic(self, path, data):
        name = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.directory, prefix='.journal-',
                                             delete=False) as stream:
                name = stream.name
                stream.write(data)
                stream.flush()
                if self.sync:
                    os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            if name is not None and os.path.exists(name):
                os.unlink(name)

    def append(self, kind, evidence):
        if self.blocked:
            return Status(False, len(self.events), error='blocked; reopen required')
        try:
            validate_evidence(evidence)
            body = dict(schema=1, seq=len(self.events) + 1, kind=kind, evidence=evidence)
            event = dict(body, sha256=digest(body))
            self._check(event)
            data = encoded(event) + b'\n'
            # Own immutable JSON copy: later caller mutation cannot alter history.
            event = json.loads(data)
            with self.log.open('r+b' if self.log.exists() else 'w+b') as stream:
                if self.tail_bytes:
                    stream.truncate(self.valid_bytes)
                stream.seek(0, os.SEEK_END)
                stream.write(data)
                stream.flush()
                if self.sync:
                    os.fsync(stream.fileno())
            self.tail_bytes = 0
            self.valid_bytes += len(data)
            self.events.append(event)
            return Status(True, len(self.events), len(data))
        except Exception as exc:
            self.blocked = True
            return Status(False, len(self.events), error=type(exc).__name__ + ': append failed')

    def write_heartbeat(self, *, epoch, phase, xp=None, route=None, forced_reason=None):
        if self.blocked:
            return Status(False, len(self.events), error='blocked; reopen required')
        try:
            row = dict(schema=1, seq=len(self.events), epoch=epoch, phase=phase,
                       xp=xp, route=route, forced_reason=forced_reason)
            validate_evidence(row)
            data = encoded(row)
            if len(data) > 4096:
                raise ValueError('heartbeat exceeds 4096 bytes')
            self._atomic(self.heartbeat, data)
            return Status(True, len(self.events), len(data))
        except Exception as exc:
            return Status(False, len(self.events), error=type(exc).__name__ + ': heartbeat failed')

    def force_snapshot(self, forced_reason):
        """Explicit terminal/safe-boundary operation, never implicit on append."""
        if self.blocked:
            return Status(False, len(self.events), error='blocked; reopen required')
        try:
            if not isinstance(forced_reason, str) or not forced_reason:
                raise ValueError('forced_reason required')
            data = encoded(dict(schema=1, last_seq=len(self.events), events=self.events,
                                forced_reason=forced_reason, sha256=digest(self.events)))
            self._atomic(self.snapshot, data)
            return Status(True, len(self.events), len(data))
        except Exception as exc:
            return Status(False, len(self.events), error=type(exc).__name__ + ': snapshot failed')
