"""Compare foreground write costs on saved Everlook s2 evidence. Never connects to WoW."""
import argparse
import json
import statistics
import tempfile
import threading
import time
from pathlib import Path

from agent_wow_evidence_writer import LatestEvidenceWriter, LiveTrialSnapshot
from build_everlook_evidence_io import ROOT


def measure(trial, checkpoint, directory, repetitions):
    report_path = directory / 'trial.json'
    checkpoint_path = directory / 'checkpoint.json'
    report_model = LiveTrialSnapshot()
    costs = {name: [] for name in ('sync_report', 'sync_checkpoint', 'submit_report', 'submit_checkpoint', 'background_drain')}

    def timed(name, action):
        start = time.perf_counter()
        action()
        costs[name].append((time.perf_counter() - start) * 1000)

    for _ in range(repetitions):
        timed('sync_report', lambda: report_path.write_text(json.dumps(trial, separators=(',', ':'), default=str), encoding='utf-8'))
        timed('sync_checkpoint', lambda: checkpoint_path.write_text(json.dumps(checkpoint), encoding='utf-8'))

    stop = threading.Event()
    failures = []
    reads = 0

    def read_continuously():
        nonlocal reads
        while not stop.is_set():
            for path, key in ((report_path, 'units'), (checkpoint_path, 'packets')):
                try:
                    document = json.loads(path.read_text(encoding='utf-8'))
                    if key not in document:
                        raise ValueError(f'missing {key}')
                    reads += 1
                except (ValueError, OSError) as exc:
                    failures.append(repr(exc))
                    return
            stop.wait(.005)

    reader = threading.Thread(target=read_continuously)
    reader.start()
    try:
        for _ in range(repetitions):
            report_writer = LatestEvidenceWriter(report_path)
            packet_writer = LatestEvidenceWriter(checkpoint_path)
            try:
                timed('submit_report', lambda: report_writer.submit(report_model.take(trial)))
                timed('submit_checkpoint', lambda: packet_writer.submit(dict(checkpoint, packets=tuple(checkpoint['packets']))))
            finally:
                timed('background_drain', lambda: (report_writer.close(), packet_writer.close()))
    finally:
        stop.set()
        reader.join()
    reported = json.loads(report_path.read_text(encoding='utf-8'))
    assert reported['live_snapshot'] and len(reported['units']) == len(trial['units'])
    assert json.loads(checkpoint_path.read_text(encoding='utf-8')) == checkpoint
    if failures or not reads:
        raise AssertionError({'reader_failures': failures, 'reader_attempts': reads})
    return {'repetitions': repetitions, 'successful_concurrent_reads': reads,
            'live_report_bytes': report_path.stat().st_size, 'packet_count': len(checkpoint['packets']),
            'duration_ms': {key: {'median': round(statistics.median(values), 2), 'max': round(max(values), 2)}
                            for key, values in costs.items()}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--temp-parent', type=Path, required=True)
    parser.add_argument('--repetitions', type=int, default=5, choices=range(2, 11))
    args = parser.parse_args()
    results = ROOT / 'results/pure_network'
    run = 'everlook_55_58_r3_20261211_s2'
    trial = json.loads((results / f'trial_{run}.json').read_text(encoding='utf-8'))
    packets = json.loads((results / f'agent_wow_bridge_{run}.checkpoint.packets.json').read_text(encoding='utf-8'))
    with tempfile.TemporaryDirectory(dir=args.temp_parent) as tmp:
        print(json.dumps(measure(trial, packets, Path(tmp), args.repetitions), indent=2))
