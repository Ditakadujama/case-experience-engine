"""Validate repaired source reviews structurally, quoting and date-wise.

Mirrors repair_trajectory50.load_repair but reports the `issues` field instead of
aborting on it, so partially finished reviews can be triaged.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import repair_trajectory50 as R  # noqa: E402


def check(sid):
    review = R.read(R.OUT / 'source_reviews' / f'{sid}.json')
    source_path = R.ORIGINAL / 'evaluator_only/source' / f'{sid}.json'
    original = R.read(source_path)
    problems = []
    if review['study_id'] != sid:
        problems.append('STUDY_ID')
    if review['source_sha256'] != R.sha(source_path):
        problems.append('STALE_SOURCE')
    if review['stage'] != 'post_prediction_source_only_label_repair_before_regrading':
        problems.append('STAGE')
    all_docs = {d['document_id']: d for d in original['baseline_documents'] + original['documents']}
    quarantine = {x['document_id']: x for x in review.get('quarantined_documents', [])}
    if not set(quarantine) <= set(all_docs):
        problems.append('UNKNOWN_QUARANTINE_DOC')
    for q in quarantine.values():
        if not q.get('reason') or not q.get('evidence'):
            problems.append(f'QUARANTINE_UNEXPLAINED {q["document_id"]}')
            continue
        for ref in q['evidence']:
            if ref['quote'] not in all_docs[ref['document_id']]['text']:
                problems.append(f'QUARANTINE_QUOTE {ref["document_id"]}')
        if q.get('scope') == 'span' and q.get('excluded_quote') not in all_docs[q['document_id']]['text']:
            problems.append(f'QUARANTINE_SPAN {q["document_id"]}')
    hidden_ids = set(all_docs)
    gold = review['events']
    if len({g['id'] for g in gold}) != len(gold):
        problems.append('DUPLICATE_EVENT_ID')
    for event in gold:
        if not event.get('event') or not event.get('baseline_difference'):
            problems.append(f'EVENT_TEXT {event["id"]}')
        if event['category'] not in ('diagnosis', 'complication', 'course', 'support', 'outcome'):
            problems.append(f'EVENT_CATEGORY {event["id"]}')
        if not (original['anchor_time'][:10] < event['event_date'] <= original['observation_end'][:10]):
            problems.append(f'EVENT_DATE {event["id"]} {event["event_date"]}')
        if not event.get('evidence'):
            problems.append(f'EVENT_UNGROUNDED {event["id"]}')
        for ref in event.get('evidence', []):
            if ref['document_id'] not in hidden_ids or ref['quote'] not in all_docs[ref['document_id']]['text']:
                problems.append(f'EVENT_QUOTE {event["id"]} {ref["document_id"]}')
    if review.get('coverage') is None:
        problems.append('NO_COVERAGE')
    return {'study_id': sid, 'events': len(gold), 'quarantined': len(quarantine),
            'issues': review.get('issues', []), 'problems': problems,
            'status': 'OK' if not problems else 'BROKEN'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sids', nargs='*')
    args = parser.parse_args()
    sids = args.sids or sorted(p.stem for p in (R.OUT / 'source_reviews').glob('*.json'))
    summary = {'OK_no_issues': 0, 'OK_with_issues': 0, 'BROKEN': 0}
    for sid in sids:
        try:
            value = check(sid)
        except Exception as exc:
            print(json.dumps({'study_id': sid, 'status': 'ERROR', 'error': f'{type(exc).__name__}: {exc}'},
                             ensure_ascii=False))
            summary['BROKEN'] += 1
            continue
        key = 'BROKEN' if value['problems'] else ('OK_no_issues' if not value['issues'] else 'OK_with_issues')
        summary[key] += 1
        print(json.dumps({k: value[k] for k in ('study_id', 'status', 'events', 'quarantined', 'problems')} |
                         {'issues': len(value['issues'])}, ensure_ascii=False))
        for issue in value['issues']:
            print('    issue:', issue[:160])
        for problem in value['problems']:
            print('    problem:', problem)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()
