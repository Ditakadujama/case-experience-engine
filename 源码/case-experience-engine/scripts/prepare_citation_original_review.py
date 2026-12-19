"""Prepare same-day original documents for every case citation in a final answer.

Feeds `review_original_sentence_refs.py`: each record holds one cited statement,
that day's linked original fields, and the comparison-time context. Offsets and
hashes are kept so a reviewer can point at literal spans.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_citation_date_binding import CITE, Source, audit_unit, read  # noqa: E402

sys.path.insert(0, str(Path('/data/.ce-remediation-20261111/candidate-datefix-summarydates-v1/src')))
try:
    from case_experience.source_review import assertion_time_context
except ImportError:  # pragma: no cover - only used on the analysis host
    def assertion_time_context(unit):
        return {'case_anchor_time': unit['anchor_time'], 'cited_events': [
            {key: event[key] for key in ('event_id', 'occurred_at', 'relative_days',
                                         'date_precision', 'time_basis') if key in event}
            for event in unit['events']]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--env', type=Path, default=Path('/data/case-experience-engine/.env'))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    answer_path, = list(args.run.glob('LQ*_AUTO/answer.private.json'))
    answer = read(answer_path)
    trace = args.run / 'traces' / answer['trace_id']
    final = read(trace / '13_final_answer.json')
    bundle = read(trace / '10_final_input.json')['CASE_EXPERIENCE']
    units = {unit['id']: unit for unit in bundle['case_evidence_units']}
    cited = list(dict.fromkeys(
        f'{case}/{group}/{index}' for case, group, index in CITE.findall(final['answer'])))
    source = Source(args.env)
    prepared = []
    for index, identifier in enumerate(cited, 1):
        unit = units[identifier]
        row = audit_unit(unit, source)
        documents, _ = source.same_day_originals(unit['case_id'], row['event_date'])
        bindings = {document['id']: {'record_id': document['id'].split('.')[0],
                                     'field': document['field'],
                                     'field_sha256': hashlib.sha256(
                                         document['text'].encode()).hexdigest()}
                    for document in documents}
        request = {'clauses': [{'id': 'C001', 'text': unit['text']}],
                   'original_documents': documents,
                   'source_context': assertion_time_context(unit)}
        record = {'trace': args.run.name, 'unit_id': identifier, 'bindings': bindings,
                  'request': request,
                  'request_sha256': hashlib.sha256(
                      json.dumps(request, ensure_ascii=False).encode()).hexdigest(),
                  'result': {'sample': index, 'status': 'SOURCE_PREPARED_SAME_DAY'}}
        name = f'U{index:03d}.private.json'
        (args.out / name).write_text(json.dumps(record, ensure_ascii=False, indent=1),
                                     encoding='utf-8')
        prepared.append({'unit': identifier, 'date': row['event_date'],
                         'documents': len(documents), 'prepared_file': name,
                         'literal_verdict': row['literal_verdict']})
    summary = {'status': 'FINISHED', 'prepared': len(prepared),
               'scope': 'same-day originals only; the date comes from the cited event',
               'records': prepared,
               'runner_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    (args.out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                           encoding='utf-8')
    print(json.dumps({key: summary[key] for key in ('status', 'prepared', 'records')},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
