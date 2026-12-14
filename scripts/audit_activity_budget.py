"""Non-overlapping activity accounting: nested durations are never added twice."""
import argparse
import heapq
import json
from collections import defaultdict
from pathlib import Path


def partition(rows, start, end):
    intervals = []
    for row in rows:
        if row.get('event') != 'end':
            continue
        a = row.get('started_at')
        duration = row.get('elapsed_seconds')
        if not isinstance(a, (int, float)) or not isinstance(duration, (int, float)):
            continue
        b = min(end, a + duration)
        a = max(start, a)
        if b > a:
            intervals.append((a, b, row['phase']))
    events = [(start, 0, -1), (end, 0, -1)]
    for index, (a, b, _) in enumerate(intervals):
        events.extend(((a, 1, index), (b, -1, index)))
    events.sort()
    active = set()
    heap = []
    totals = defaultdict(float)
    last = start
    for at, direction, index in events:
        while heap and heap[0][1] not in active:
            heapq.heappop(heap)
        # The innermost/latest-start operation owns each slice of wall time.
        phase = intervals[heap[0][1]][2] if heap else 'unrecorded'
        totals[phase] += at-last
        last = at
        if direction == 1:
            active.add(index)
            heapq.heappush(heap, (-intervals[index][0], index))
        elif direction == -1:
            active.discard(index)
    return dict(totals)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder', type=Path, default=Path('results/pure_network'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    runs = []
    for report in sorted(args.folder.glob('efficiency_level13_boar_*.json')):
        data = json.loads(report.read_bytes())
        start, end = data.get('preparation_started_at'), data.get('finished_at')
        if not start or not end:
            continue
        activity = args.folder / ('activity_' + data['run_id'] + '.jsonl')
        rows = []
        with activity.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
        exclusive = partition(rows, start, end)
        runs.append({'run': data['run_id'], 'wall_seconds': end-start,
                     'exclusive_activity_seconds': exclusive,
                     'legacy_timing_seconds': data.get('timings', {}),
                     'legacy_unclassified_seconds': end-start-sum(data.get('timings', {}).values()),
                     'boundary': 'Activity and legacy timers are separate views; do not sum them.'})
    aggregate = defaultdict(float)
    for run in runs:
        for key, seconds in run['exclusive_activity_seconds'].items():
            aggregate[key] += seconds
    result = {'method': 'latest-start completed interval wins; uncovered time explicit',
              'runs': runs, 'exclusive_activity_seconds': dict(aggregate),
              'wall_seconds': sum(r['wall_seconds'] for r in runs),
              'boundary': 'Unrecorded includes sleeps, report I/O and untimed Python logic; '
                          'historical evidence cannot honestly subdivide it further.'}
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2)
    print(json.dumps({key: value for key, value in result.items() if key != 'runs'}, indent=2))


if __name__ == '__main__':
    main()
