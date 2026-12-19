"""Summarize fixed-cohort failure stages without exporting clinical content."""
from collections import Counter
import json
from pathlib import Path
import os
import re

root = Path(os.environ.get('REPLAY_AUDIT_ROOT', '/data/.ce-remediation-20261111/frozen-cohort-replay'))
counts = Counter()
rows = []
for file in sorted(root.glob('Q*.result.json')):
    row = json.loads(file.read_text())
    revision = re.search(r'-v(\d+)$',root.name)
    request_id = ('FROZEN_V'+revision[1]+'_' if revision else 'FROZEN_') + row['sample'] + '_20261111'
    traces = list((root / 'traces').glob(request_id + '_*'))
    item = {'sample': row['sample'], 'status': row['status'],
        'experience_status': row.get('experience_status'), 'error_type': row.get('type')}
    if traces:
        trace = traces[0]
        failures = []
        for path in sorted(trace.glob('model_*_failure.json')):
            data = json.loads(path.read_text())
            failures.append({'stage': data.get('stage'), 'type': data.get('type')})
        item['model_failures'] = failures
        failure = trace / 'failure.json'
        if failure.exists():
            data = json.loads(failure.read_text())
            # This is a machine error or a hard-coded validator message, never
            # a model answer or source sentence.
            item['failure'] = data
        timing = trace / 'timings.json'
        if timing.exists():
            item['stage_errors'] = json.loads(timing.read_text()).get('errors', {})
        response = trace / 'response.json'
        if response.exists():
            data = json.loads(response.read_text())
            item['experience_reason'] = data.get('reason')
        for failure in failures:
            counts[failure['stage'] + ':' + failure['type']] += 1
    rows.append(item)
print(json.dumps({'root': root.name, 'model_failure_counts': dict(counts), 'rows': rows}, ensure_ascii=False, indent=2))
