"""Match each retry to the unchanged original request and actual model response."""
import base64
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, MATCHER_STAGE + '/src')
sys.path.insert(0, EXPERIENCE_STAGE + '/src')
from case_experience.source_review import reconcile_combined_verdict
from clinical_matcher.providers import parse_json


def read(path):
    return json.loads(path.read_bytes())


def checked_body(record):
    raw = base64.b64decode(record['body_base64'], validate=True)
    assert record['original_bytes_fully_retained']
    assert len(raw) == record['original_bytes'] == record['stored_bytes']
    assert hashlib.sha256(raw).hexdigest() == record['original_sha256'] == record['stored_sha256']
    return json.loads(raw)


def audit(root, parent):
    summary_path = root / 'summary.json'
    summary = read(summary_path) if summary_path.is_file() else None
    if summary is not None:
        assert summary['status'] == 'FINISHED'
    max_input_chars = summary['max_input_chars'] if summary else (
        read(root / 'launch.json').get('max_input_chars', 60000))
    responses = {}
    for path in sorted((root / 'model_calls').glob('CALL_*.json')):
        call = read(path)
        assert call['metadata']['run_id'] == root.name
        payload = checked_body(call['request'])
        if call['state'] == 'HTTP_RECEIVED' and call['response']['status_code'] == 200:
            body = checked_body(call['response'])
            choice = body['choices'][0]
            assert choice.get('finish_reason') == 'stop'
            wire = payload['messages'][1]['content']
            responses.setdefault(wire, []).append((parse_json(choice['message']['content']), body['model']))
    statuses = Counter()
    files = {}
    for path in sorted(root.glob('U*.json')):
        data = path.read_bytes()
        try:
            result = json.loads(data)
        except json.JSONDecodeError:
            if summary is not None:
                raise
            continue
        parent_name, index = path.stem.rsplit('-', 1)
        assert int(index) == result['combined_call_index']
        source = parent / (parent_name + '.json')
        assert hashlib.sha256(source.read_bytes()).hexdigest() == result['parent_sha256']
        original = read(source)
        prior = original['combined_reviews'][int(index)]
        assert prior['error_type'] == 'ValueError' and 'output' not in prior
        assert prior['request'] == result['request']
        wire = json.dumps(result['request'], ensure_ascii=False)
        assert 22000 < len(wire) == result['input_chars'] <= max_input_chars
        if 'output' in result:
            if wire not in responses and summary is None:
                continue
            assert (result['output'], result['model']) in responses[wire]
        if 'error_type' not in result:
            clause, = result['output']['clauses']
            assert clause['id'] == prior['clause_id']
            allowed = {span['id'] for span in result['request']['original_spans']}
            assert set(clause['span_ids']) <= allowed
            assert bool(clause['span_ids']) == (clause['verdict'] != 'NOT_FOUND')
            previous = next(row for row in original['clause_outcomes'] if row['clause_id'] == clause['id'])
            assert previous['status'] == 'REVIEW_INCOMPLETE'
            expected = reconcile_combined_verdict(
                {row['verdict'] for row in previous['partition_judgments']}, clause['verdict'])
            assert expected == result['status']
        else:
            assert result['status'] == 'REVIEW_INCOMPLETE'
        statuses[result['status']] += 1
        files[path.name] = hashlib.sha256(data).hexdigest()
    if summary is not None:
        assert len(files) == summary['rechecked'] and statuses == Counter(summary['clause_statuses'])
    return {'status': 'VERIFIED' if summary else 'VERIFIED_PARTIAL',
            'retried': len(files), 'clause_statuses': dict(statuses),
            'http_responses_verified': sum(len(values) for values in responses.values()),
            'result_file_sha256': files}


if __name__ == '__main__':
    parent = Path(REVIEW_ROOT)
    roots = [Path(value) for value in globals().get('RECHECK_ROOTS', [globals().get('RECHECK_ROOT')])]
    files = {}
    checks = {}
    for root in roots:
        if not root.is_dir():
            continue
        checked = audit(root, parent)
        for name in checked['result_file_sha256']:
            assert name not in files
            files[name] = root / name
        checks[root.name] = checked
    units = Counter()
    clauses = Counter()
    reconciled = 0
    for path in sorted(parent.glob('U*.private.json')):
        try:
            record = read(path)
        except json.JSONDecodeError:
            continue
        updates = {}
        for index, prior in enumerate(record.get('combined_reviews', [])):
            retry = files.get(f'{path.stem}-{index}.json')
            if retry is not None:
                updates[prior['clause_id']] = read(retry)['status']
        statuses = [updates.get(row['clause_id'], row['status']) for row in record['clause_outcomes']]
        clauses.update(statuses)
        reconciled += len(updates)
        if not statuses or record['result']['status'] == 'NO_BOUND_SAME_DAY_ORIGINAL':
            units['NO_BOUND_SAME_DAY_ORIGINAL'] += 1
        elif 'REVIEW_INCOMPLETE' in statuses:
            units['REVIEW_INCOMPLETE'] += 1
        elif all(status == 'SUPPORTED' for status in statuses):
            units['MODEL_SUPPORT_ALL'] += 1
        else:
            units['MODEL_SUPPORT_INCOMPLETE'] += 1
    assert reconciled == len(files)
    print(json.dumps({'status': 'VERIFIED_RECHECKS', 'verified_runs': checks,
                      'reviewed_units': sum(units.values()), 'reconciled_clauses': reconciled,
                      'unit_statuses': dict(units), 'clause_statuses': dict(clauses),
                      'clinical_validation': False}))
