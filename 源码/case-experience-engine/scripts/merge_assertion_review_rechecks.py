"""Report updated source judgments while preserving the first review and retries."""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path

base = Path('/data/.ce-remediation-20261111')
prior = base/'assertion50-original-review-v1'
retries = base/'assertion50-citation-recheck-v1'
output = base/'assertion50-review-reconciled-v1'


def read(path):
    return json.loads(path.read_text())


corrections = {}
for path in retries.glob('R*.private.json'):
    row = read(path)
    key = (row['sample'], row['stage'], row['call_index'])
    assert key not in corrections
    corrections[key] = row
assert len(corrections) == read(retries/'summary.json')['calls'] == 5

unit_counts, clause_counts = Counter(), Counter()
rows = []
applied = set()
for path in sorted(prior.glob('U*.private.json')):
    original = read(path)
    relevant = {key: value for key, value in corrections.items() if key[0] == path.name}
    if not relevant:
        statuses = [row['status'] for row in original['clause_outcomes']]
        unit_status = original['result']['status']
    else:
        original_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        calls = [('partition', index, request, response)
                 for index, (request, response) in enumerate(zip(original['requests'], original['responses']))]
        calls.extend(('combined', index, response['request'], response)
                     for index, response in enumerate(original.get('combined_reviews', [])))
        labels = {row['clause_id']: set() for row in original['clause_outcomes']}
        incomplete = set()
        for stage, index, request, response in calls:
            key = (path.name, stage, index)
            replacement = relevant.get(key)
            if replacement:
                assert response.get('error_type')
                assert replacement['parent_sha256'] == original_sha and replacement['request'] == request
                applied.add(key)
                if replacement['result']['status'] == 'VALIDATED':
                    response = {'output':replacement['proposed']}
            if response.get('error_type'):
                incomplete.update(clause['id'] for clause in request['clauses'])
                continue
            for clause in response['output']['clauses']:
                labels[clause['id']].add(clause['verdict'])
        statuses = []
        for identifier, values in labels.items():
            if identifier in incomplete:
                status = 'REVIEW_INCOMPLETE'
            elif 'CONTRADICTED' in values and values & {'SUPPORTED', 'PARTIAL'}:
                status = 'CONFLICTING_MODEL_JUDGMENTS'
            else:
                status = next((label for label in ('CONTRADICTED','SUPPORTED','PARTIAL','NOT_FOUND')
                               if label in values), 'NOT_FOUND')
            statuses.append(status)
        unit_status = 'MODEL_SUPPORT_ALL' if statuses and set(statuses) == {'SUPPORTED'} else 'MODEL_SUPPORT_INCOMPLETE'
        if incomplete:
            unit_status = 'REVIEW_INCOMPLETE'
    clause_counts.update(statuses)
    unit_counts[unit_status] += 1
    rows.append({'sample':path.name, 'old_status':original['result']['status'], 'status':unit_status,
                 'clause_statuses':statuses, 'targeted_recheck':bool(relevant)})
assert applied == corrections.keys() and len(rows) == 50
os.umask(0o077)
output.mkdir(mode=0o700, exist_ok=False)
(output/'reconciled.private.json').write_text(json.dumps(rows, indent=2))
result = {'status':'FINISHED', 'assertions':len(rows), 'rechecked_assertions':sum(row['targeted_recheck'] for row in rows),
          'unit_statuses':dict(unit_counts), 'clause_statuses':dict(clause_counts),
          'scope':'automated recheck only; discordant positive and contradictory judgments retained'}
(output/'summary.json').write_text(json.dumps(result, indent=2))
print(json.dumps(result))
