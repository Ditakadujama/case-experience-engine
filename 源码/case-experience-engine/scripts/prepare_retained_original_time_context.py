"""Attach frozen comparison anchors to the original-note review inputs."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, STAGE + '/src')
from case_experience.source_review import assertion_time_context
from case_experience.models import Timeline
from case_experience.temporal import event_payload


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    os.umask(0o077)
    base = Path(BASE)
    source = Path(globals().get('PREPARATION', base / 'retained-slice-literal-originals-v3' / 'prepared'))
    source_summary = read(source / 'summary.json')
    original_hashes = {p.name: sha(p) for p in sorted(source.glob('U*.private.json'))}
    assert hashlib.sha256(json.dumps(original_hashes, sort_keys=True).encode()).hexdigest() == (
        source_summary['prepared_inputs_sha256'])
    assert source_summary['status'] == 'FINISHED' and len(original_hashes) == source_summary['units']
    output = Path(OUTPUT)
    output.mkdir(mode=0o700, exist_ok=False)
    for path in sorted(source.glob('U*.private.json')):
        record = read(path)
        trace = Path(record['trace'])
        anchors = set()
        for call_path in trace.glob('model_evidence_*.json'):
            call = read(call_path)
            if call.get('status') != 'validated' or 'messages' not in call:
                continue
            payload = json.loads(call['messages'][1]['content'])
            for case in payload['cases']:
                if case['case_id'] == record['case_id']:
                    anchors.add(case['anchor_time'])
        assert len(anchors) == 1
        anchor = datetime.fromisoformat(anchors.pop())
        item = next(row for row in read(trace / '05_case_evidence.json')
                    if row['case_id'] == record['case_id'])
        claim = item[record['group']][record['index']]
        assert hashlib.sha256(claim['text'].encode()).hexdigest() == record['claim_sha256']
        timeline = Timeline.model_validate(next(row for row in read(trace / 'raw_timelines.json')
                                               if row['case_id'] == record['case_id']))
        events = {event.event_id: event for event in timeline.events}
        unit = {'anchor_time': anchor.isoformat(),
                'events': [event_payload(events[ref], anchor) for ref in claim['event_refs']]}
        context = assertion_time_context(unit)
        request = {**record['request'], 'source_context': context}
        assert request['original_documents'] == record['request']['original_documents']
        updated = {**record, 'request': request, 'parent_preparation_sha256': sha(path),
                   'request_sha256': hashlib.sha256(json.dumps(request, ensure_ascii=False).encode()).hexdigest()}
        (output / path.name).write_text(json.dumps(updated, ensure_ascii=False) + '\n')
    hashes = {p.name: sha(p) for p in sorted(output.glob('U*.private.json'))}
    summary = {'status': 'FINISHED', 'units': len(hashes),
               'prepared_inputs_sha256': hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(),
               'original_documents_unchanged': True, 'comparison_anchors_from_saved_cases': True}
    assert set(hashes) == set(original_hashes)
    (output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
