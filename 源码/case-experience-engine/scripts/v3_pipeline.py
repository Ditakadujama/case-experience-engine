"""V3 pipeline: reuse the v2 machinery with v3 labels and the decided answer set."""
import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import repair_trajectory50 as R  # noqa: E402

V3 = ROOT / 'data/experiments/trajectory50_v3_20261013'
V2 = ROOT / 'data/experiments/trajectory50_repaired_20261013_v2'
CATEGORIES = ('diagnosis', 'complication', 'course', 'support', 'outcome')


def load_v3(sid):
    """V3 source + gold, validated the same way as v2 but for the v3 schema."""
    review = R.read(V3 / 'source_reviews' / f'{sid}.json')
    original = R.read(R.ORIGINAL / 'evaluator_only/source' / f'{sid}.json')
    quarantine = {q['document_id']: q for q in review.get('quarantined_documents', [])}
    all_docs = {d['document_id']: d for d in original['baseline_documents'] + original['documents']}
    source = dict(original)
    for phase in ('baseline_documents', 'documents'):
        source[phase] = []
        for doc in original[phase]:
            q = quarantine.get(doc['document_id'])
            if q is None:
                source[phase].append(doc)
            elif q.get('scope', 'document') == 'span':
                source[phase].append({**doc, 'text': doc['text'].replace(q['excluded_quote'],
                                                                         '[不相容模板段落已隔离]')})
    hidden = {d['document_id']: d for d in source['documents']}
    gold = review['events']
    assert gold and len({g['id'] for g in gold}) == len(gold)
    for event in gold:
        assert event['category'] in CATEGORIES
        assert original['anchor_time'][:10] < event['event_date'] <= original['observation_end'][:10]
        assert event['evidence']
        for ref in event['evidence']:
            assert ref['document_id'] in hidden and ref['quote'] in hidden[ref['document_id']]['text'], \
                f'GOLD_QUOTE {sid} {event["id"]}'
    return source, gold, review


def prediction_paths(sid):
    value = R.read(V3 / 'input_impact' / f'{sid}.json')
    base = V2 if value['answer_source'] == 'v2_rerun' else R.ORIGINAL
    return {arm: base / 'predictions' / f'{sid}_{arm}.json' for arm in ('A', 'B', 'C', 'D')}


def prepare_patient(sid):
    source, gold, review = load_v3(sid)
    impact = R.read(V3 / 'input_impact' / f'{sid}.json')
    paths = prediction_paths(sid)
    unique = {}; assignments = {}; statuses = {}; prediction_hashes = {}
    for arm in ('A', 'B', 'C', 'D'):
        forecast = R.read(paths[arm]); statuses[arm] = forecast['status']; prediction_hashes[arm] = R.sha(paths[arm])
        assignments[arm] = []
        if forecast['status'] != 'READY':
            continue
        for position, event in enumerate(forecast['prediction']['events']):
            unique.setdefault(event['event'], len(unique))
            assignments[arm].append({'prediction_index': position, 'unique_index': unique[event['event']]})
    predictions = [{'prediction_index': idx, 'event': event} for event, idx in unique.items()]
    packet = {'study_id': sid, 'source': source, 'gold': gold, 'predictions': predictions,
              'source_review_sha256': R.sha(V3 / 'source_reviews' / f'{sid}.json'),
              'label_version': 'v3_post_prediction_source_revision'}
    book = {'study_id': sid, 'assignments': assignments, 'statuses': statuses,
            'prediction_files': {a: str(p) for a, p in paths.items()}, 'prediction_hashes': prediction_hashes,
            'input_impact': impact, 'packet_hash': R.digest(packet)}
    R.write(V3 / 'evaluator_only/mapping' / f'{sid}.json', book)
    R.write(V3 / 'regrade_packets' / f'{sid}.json', packet)
    R.write(V3 / 'evaluator_only/source' / f'{sid}.json', source)
    R.write(V3 / 'evaluator_only/gold_by_patient' / f'{sid}.json', gold)
    return packet


def prepare():
    manifest = R.read(R.ORIGINAL / 'manifest.json')
    total = 0
    for patient in manifest['patients']:
        packet = prepare_patient(patient['study_id'])
        total += len(packet['predictions'])
    print(json.dumps({'patients': len(manifest['patients']), 'unique_predictions': total}, ensure_ascii=False))


def propose(wait_seconds):
    R.OUT = V3
    R.prepare_patient = prepare_patient
    R.load_repair = load_v3
    asyncio.run(R.proposals(wait_seconds))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('prepare', 'propose'))
    parser.add_argument('--wait-seconds', type=int, default=150)
    args = parser.parse_args()
    if args.stage == 'prepare':
        prepare()
    else:
        propose(args.wait_seconds)


if __name__ == '__main__':
    main()
