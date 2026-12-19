"""Measure completed request latency and model attempts from isolated replay traces."""
from collections import Counter, defaultdict
from datetime import datetime
import json
from math import ceil
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def distribution(values):
    ordered = sorted(values)
    return {'samples': len(ordered),
            'p50_ms': round(ordered[ceil(len(ordered) * .50) - 1], 1),
            'p95_ms': round(ordered[ceil(len(ordered) * .95) - 1], 1)}


def audit(root):
    latencies = defaultdict(list)
    attempts = Counter()
    failures = Counter()
    spans = []
    index_counts = set()
    corrected = 0
    for result in sorted(root.glob('LQ*_AUTO/result.json')):
        row = read(result)
        if 'error_type' in row:
            failures['runner/' + row['error_type']] += 1
            continue
        answer = read(result.parent / 'answer.private.json')
        trace = root / 'traces' / answer['trace_id']
        manifest = read(trace / 'manifest.json')
        build = read(trace / 'response.json')
        assert manifest['trace_id'] == trace.name and build['status'] == row['build_status']
        timings = build['timings_ms']
        total = timings['total']
        assert total >= 0
        latencies['all_completed'].append(total)
        recalled = (trace / 'matcher_recall_request.json').is_file()
        latencies['recall_attempted' if recalled else 'no_recall'].append(total)
        for stage, duration in timings.items():
            if stage != 'total':
                assert duration >= 0
                latencies['stage/' + stage].append(duration)
        start = datetime.fromisoformat(manifest['timestamp']).timestamp()
        spans.append((start, start + total / 1000))
        corrected += answer['corrected']
        for path in trace.glob('model_*.json'):
            record = read(path)
            if 'messages' in record:
                attempts[record['stage']] += 1
            if path.name.endswith('_failure.json') and 'type' in record:
                failures[record['stage'] + '/' + record['type']] += 1
        diagnostics = build.get('diagnostics', {})
        if 'matcher_eligible_cases' in diagnostics:
            index_counts.add((diagnostics['matcher_eligible_cases'], diagnostics['matcher_unindexed_cases']))
    ordered = sorted(spans)
    assert all(left[1] <= right[0] + .1 for left, right in zip(ordered, ordered[1:]))
    seconds = max(end for _, end in spans) - min(start for start, _ in spans)
    return {
        'status': 'MEASURED_COMPLETED_REQUESTS', 'completed': len(spans),
        'latencies': {key: distribution(values) for key, values in sorted(latencies.items())},
        'first_to_last_completed_seconds': round(seconds, 3),
        'completed_per_minute': round(60 * len(spans) / seconds, 3),
        'answer_correction_requests': corrected, 'saved_model_attempts': dict(attempts),
        'saved_model_errors': dict(failures),
        'matcher_eligible_and_unindexed_counts': sorted(index_counts),
        'scope': 'single sequential request stream, concurrent model stages, completed records only',
    }


if __name__ == '__main__':
    print(json.dumps(audit(Path(REPLAY_ROOT))))
