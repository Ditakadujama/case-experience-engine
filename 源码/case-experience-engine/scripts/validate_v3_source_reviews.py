"""V3 acceptance checks for source labels.

Fix over v2: event evidence is validated against the *correct phase* after
quarantine (observation-window events must cite hidden documents; the baseline
may only appear in baseline_difference text). Also checks id integrity, the
change log and the quarantine evidence.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import repair_trajectory50 as R  # noqa: E402

V3 = ROOT / 'data/experiments/trajectory50_v3_20261013'
CATEGORIES = ('diagnosis', 'complication', 'course', 'support', 'outcome')
ACTIONS = ('retain', 'revise', 'delete', 'merge', 'split', 'add')


def clean_source(sid, review):
    """Apply this review's quarantine to the original record."""
    original = R.read(R.ORIGINAL / 'evaluator_only/source' / f'{sid}.json')
    quarantine = {q['document_id']: q for q in review.get('quarantined_documents', [])}
    all_docs = {d['document_id']: d for d in original['baseline_documents'] + original['documents']}
    out = {'baseline_documents': [], 'documents': []}
    for phase in ('baseline_documents', 'documents'):
        for doc in original[phase]:
            q = quarantine.get(doc['document_id'])
            if q is None:
                out[phase].append(doc)
            elif q.get('scope', 'document') == 'span':
                out[phase].append({**doc, 'text': doc['text'].replace(q['excluded_quote'],
                                                                     '[不相容模板段落已隔离]')})
    return original, out, quarantine, all_docs


def check(sid):
    problems = []
    review = R.read(V3 / 'source_reviews' / f'{sid}.json')
    original, source, quarantine, all_docs = clean_source(sid, review)
    if review.get('study_id') != sid:
        problems.append('STUDY_ID')
    if review.get('source_sha256') != R.sha(R.ORIGINAL / 'evaluator_only/source' / f'{sid}.json'):
        problems.append('SOURCE_HASH')
    if review.get('stage') != 'post_prediction_source_only_label_revision':
        problems.append('STAGE')
    if review.get('blind_to_predictions') is not True:
        problems.append('BLIND_FLAG_MISSING')
    if review.get('issues'):
        problems.append(f'UNRESOLVED_ISSUES {review["issues"]}')

    # quarantine must be evidenced with literal conflicting text from the original
    for q in quarantine.values():
        doc = all_docs.get(q['document_id'])
        if doc is None:
            problems.append(f'QUARANTINE_UNKNOWN_DOC {q["document_id"]}')
            continue
        if not q.get('reason') or not q.get('evidence'):
            problems.append(f'QUARANTINE_UNEXPLAINED {q["document_id"]}')
            continue
        for ref in q['evidence']:
            if ref['document_id'] not in all_docs or ref['quote'] not in all_docs[ref['document_id']]['text']:
                problems.append(f'QUARANTINE_QUOTE {q["document_id"]}')
        if q.get('scope', 'document') == 'span' and q.get('excluded_quote', '') not in doc['text']:
            problems.append(f'QUARANTINE_SPAN {q["document_id"]}')
    hidden_ids = {d['document_id'] for d in source['documents']}
    baseline_ids = {d['document_id'] for d in source['baseline_documents']}

    events = review['events']
    ids = [e['id'] for e in events]
    if len(set(ids)) != len(ids):
        problems.append('DUPLICATE_EVENT_ID')
    for e in events:
        if not e.get('event') or not e.get('baseline_difference'):
            problems.append(f'EVENT_TEXT {e["id"]}')
        if e.get('category') not in CATEGORIES:
            problems.append(f'EVENT_CATEGORY {e["id"]} {e.get("category")}')
        if not (original['anchor_time'][:10] < e['event_date'] <= original['observation_end'][:10]):
            problems.append(f'EVENT_DATE {e["id"]} {e["event_date"]}')
        if e.get('event_source') not in ('v2_retained', 'v2_revised', 'new_added'):
            problems.append(f'EVENT_SOURCE {e["id"]}')
        if not e.get('evidence'):
            problems.append(f'EVENT_UNGROUNDED {e["id"]}')
        for ref in e.get('evidence', []):
            if ref['document_id'] in baseline_ids:
                problems.append(f'EVIDENCE_FROM_BASELINE {e["id"]} {ref["document_id"]}')
            elif ref['document_id'] not in hidden_ids:
                problems.append(f'EVIDENCE_UNKNOWN_DOC {e["id"]} {ref["document_id"]}')
            elif ref['quote'] not in next(d['text'] for d in source['documents']
                                          if d['document_id'] == ref['document_id']):
                problems.append(f'EVIDENCE_QUOTE {e["id"]} {ref["document_id"]}')
        if not e.get('review_note'):
            problems.append(f'EVENT_NOTE_MISSING {e["id"]}')
    changes = review.get('changes', [])
    v2 = {e['id'] for e in R.read(R.OUT / 'evaluator_only/gold_by_patient' / f'{sid}.json')}
    seen = set()
    for c in changes:
        if c.get('action') not in ACTIONS:
            problems.append(f'CHANGE_ACTION {c.get("v2_event_id")}')
        if c.get('action') != 'add':
            if c.get('v2_event_id') not in v2:
                problems.append(f'CHANGE_UNKNOWN_V2 {c.get("v2_event_id")}')
            seen.add(c.get('v2_event_id'))
        for new_id in c.get('new_event_ids', []):
            if new_id not in set(ids):
                problems.append(f'CHANGE_UNKNOWN_NEW {new_id}')
    if seen != v2:
        problems.append(f'CHANGE_LOG_INCOMPLETE missing={sorted(v2 - seen)[:6]}')
    if review.get('coverage', {}).get('searched_omissions') is None:
        problems.append('NO_OMISSION_SEARCH_RECORD')
    return {'study_id': sid, 'events': len(events), 'quarantined': len(quarantine),
            'diagnosis': sum(e['category'] == 'diagnosis' for e in events), 'problems': problems,
            'status': 'OK' if not problems else 'BROKEN'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sids', nargs='*')
    args = parser.parse_args()
    sids = args.sids or sorted(p.stem for p in (V3 / 'source_reviews').glob('*.json'))
    ok = broken = 0
    for sid in sids:
        try:
            value = check(sid)
        except Exception as exc:
            print(json.dumps({'study_id': sid, 'status': 'ERROR', 'error': f'{type(exc).__name__}: {exc}'},
                             ensure_ascii=False)); broken += 1; continue
        ok += value['status'] == 'OK'; broken += value['status'] != 'OK'
        print(json.dumps(value, ensure_ascii=False))
    print(json.dumps({'checked': len(sids), 'OK': ok, 'BROKEN': broken}, ensure_ascii=False))


if __name__ == '__main__':
    main()
