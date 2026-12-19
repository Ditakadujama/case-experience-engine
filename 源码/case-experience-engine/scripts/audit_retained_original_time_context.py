"""Check comparison markers against retained model messages and source timelines."""
from collections import Counter
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    base = Path(BASE)
    source = base / 'retained-slice-literal-originals-v3' / 'prepared'
    prepared = base / 'retained-original-time-context-v2'
    expected = read(prepared / 'summary.json')
    hashes = {path.name: sha(path) for path in sorted(prepared.glob('U*.private.json'))}
    assert hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest() == expected['prepared_inputs_sha256']
    counts = Counter()
    calls = set()
    for name in hashes:
        row = read(prepared / name)
        parent = source / name
        assert sha(parent) == row['parent_preparation_sha256']
        old = read(parent)
        assert row['request']['clauses'] == old['request']['clauses']
        assert row['request']['original_documents'] == old['request']['original_documents']
        trace = Path(row['trace'])
        context = row['request']['source_context']
        anchors = set()
        for path in trace.glob('model_evidence_*.json'):
            call = read(path)
            if call.get('status') != 'validated' or 'messages' not in call:
                continue
            wire = call['messages'][1]['content']
            digest = hashlib.sha256(wire.encode()).hexdigest()
            if 'encoded_input_sha256' in call:
                assert digest == call['encoded_input_sha256']
            if path not in calls:
                counts['messages_with_saved_input_hash' if 'encoded_input_sha256' in call
                       else 'legacy_messages_without_saved_input_hash'] += 1
                calls.add(path)
            anchors.update(case['anchor_time'] for case in json.loads(wire)['cases']
                           if case['case_id'] == row['case_id'])
        assert anchors == {context['case_anchor_time']}
        timeline = next(t for t in read(trace / 'raw_timelines.json')
                        if t['case_id'] == row['case_id'])
        events = {event['event_id']: event for event in timeline['events']}
        for event in context['cited_events']:
            assert events[event['event_id']]['occurred_at'] == event['occurred_at']
            counts['cited_event_dates_checked'] += 1
        assert context['historical_availability'] == 'UNKNOWN'
        counts['units_checked'] += 1
    assert counts['units_checked'] == 173
    print(json.dumps({'status': 'VERIFIED_RETAINED_MESSAGES', 'counts': dict(counts),
                      'original_documents_and_claims_unchanged': True,
                      'prepared_inputs_sha256': expected['prepared_inputs_sha256']}))


if __name__ == '__main__':
    main()
