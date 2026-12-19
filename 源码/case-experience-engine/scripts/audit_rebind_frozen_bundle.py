"""Re-bind a frozen bundle's cited units with the corrected summary dates.

The bundle text and its source offsets are byte-identical to the frozen run; only
the event date is taken from the fixed parser. This isolates the date-binding
change from any new model output: same claims, corrected day, same-day originals
re-checked.
"""
import argparse
from collections import Counter
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_citation_date_binding import CITE, Source, audit_unit, read  # noqa: E402

sys.path.insert(0, str(Path('/data/.ce-remediation-20261111/candidate-datefix-summarydates-v1/src')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from case_experience.summary_source import parse_summary  # noqa: E402


def corrected_dates(snapshot):
    row = dict(snapshot)
    for key in ('generated_at', 'created_at', 'updated_at'):
        if row.get(key):
            row[key] = datetime.fromisoformat(str(row[key]))
    if row.get('summary_through_date'):
        row['summary_through_date'] = date.fromisoformat(str(row['summary_through_date'])[:10])
    timeline = parse_summary(row)
    mapping = {}
    for event in timeline.events:
        for ref in event.source_refs:
            mapping[(ref.record_id, ref.field, getattr(ref, 'source_start', None))] = {
                'date': event.occurred_at.date().isoformat(), 'event_id': event.event_id}
    return mapping


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--env', type=Path, default=Path('/data/case-experience-engine/.env'))
    args = parser.parse_args()
    answer_path, = list(args.run.glob('LQ*_AUTO/answer.private.json'))
    answer = read(answer_path)
    trace = args.run / 'traces' / answer['trace_id']
    final = read(trace / '13_final_answer.json')
    bundle = read(trace / '10_final_input.json')['CASE_EXPERIENCE']
    units = {unit['id']: unit for unit in bundle['case_evidence_units']}
    timelines = {timeline['case_id']: timeline for timeline in
                 read(trace / 'raw_timelines.json')}
    maps = {case: corrected_dates(timeline['raw_source_snapshot'])
            for case, timeline in timelines.items()}
    cited = list(dict.fromkeys(
        f'{case}/{group}/{index}' for case, group, index in CITE.findall(final['answer'])))
    source = Source(args.env)
    rows = []
    for identifier in cited:
        if identifier not in units:
            continue
        unit = units[identifier]
        event = unit['events'][0]
        ref = event['source_refs'][0]
        key = (ref['record_id'], ref['field'], ref.get('source_start'))
        corrected = maps.get(unit['case_id'], {}).get(key)
        before = audit_unit(unit, source)
        after_unit = json.loads(json.dumps(unit))
        if corrected:
            after_unit['events'][0]['occurred_at'] = corrected['date'] + 'T00:00:00+08:00'
        after = audit_unit(after_unit, source)
        rows.append({'unit_id': identifier,
                     'frozen_event_date': event['occurred_at'][:10],
                     'corrected_event_date': (corrected or {}).get('date'),
                     'corrected_event_id': (corrected or {}).get('event_id'),
                     'before': {'date_conflict': any(r['date_conflict'] for r in before['references']),
                                'literal_verdict': before['literal_verdict'],
                                'quantities_found': before['quantities_found'],
                                'quantities_total': before['quantities_total'],
                                'same_day_documents': before['same_day_original_documents']},
                     'after': {'date_conflict': any(r['date_conflict'] for r in after['references']),
                               'literal_verdict': after['literal_verdict'],
                               'quantities_found': after['quantities_found'],
                               'quantities_total': after['quantities_total'],
                               'same_day_documents': after['same_day_original_documents'],
                               'missing': [q['value'] + q['unit'] for q in after['quantities']
                                           if not q['found_with_unit_same_day']]}})
    summary = {
        'status': 'FINISHED',
        'run': str(args.run),
        'answer_sha256': hashlib.sha256(final['answer'].encode()).hexdigest(),
        'cited_units': len(rows),
        'date_conflicts_before': [row['unit_id'] for row in rows if row['before']['date_conflict']],
        'date_conflicts_after': [row['unit_id'] for row in rows if row['after']['date_conflict']],
        'literal_verdicts_before': dict(Counter(row['before']['literal_verdict'] for row in rows)),
        'literal_verdicts_after': dict(Counter(row['after']['literal_verdict'] for row in rows)),
        'scope': ('same frozen bundle text and source offsets; only the event day comes from the '
                  'fixed parser before querying that day\'s originals'),
        'units': rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({key: summary[key] for key in
                      ('cited_units', 'date_conflicts_before', 'date_conflicts_after',
                       'literal_verdicts_before', 'literal_verdicts_after')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
