"""V3 acceptance gate for the regrading stage.

Checks, per patient and overall: index coverage over unique predictions, unique
prediction -> arm mapping integrity, duplicate-hit limits, phase-correct evidence,
binding of each judgement to the packet and of each packet to the label/answer files.
"""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import repair_trajectory50 as R  # noqa: E402
import v3_pipeline as P  # noqa: E402
from reaudit_trajectory50 import check_judgement, independent_score  # noqa: E402

V3 = P.V3
SCOPES = ('core_event', 'diagnosis_confirmed', 'process_only')


def check(sid):
    problems = []
    packet = R.read(V3 / 'regrade_packets' / f'{sid}.json')
    mapping = R.read(V3 / 'evaluator_only/mapping' / f'{sid}.json')
    review = R.read(V3 / 'regrade_reviews' / f'{sid}.json')

    # packet bound to the label revision and to the answer files
    if packet['source_review_sha256'] != R.sha(V3 / 'source_reviews' / f'{sid}.json'):
        problems.append('PACKET_LABEL_UNBOUND')
    if review['packet_hash'] != R.digest(packet):
        problems.append('REVIEW_PACKET_UNBOUND')
    if review.get('status') != 'READY' or review.get('issues'):
        problems.append('REVIEW_NOT_READY')
    for arm, path in mapping['prediction_files'].items():
        if R.sha(Path(path)) != mapping['prediction_hashes'][arm]:
            problems.append(f'ANSWER_FILE_CHANGED {arm}')
    if mapping['packet_hash'] != R.digest(packet):
        problems.append('MAPPING_PACKET_UNBOUND')

    # rebuild the packet from source and confirm it is reproducible
    rebuilt = P.prepare_patient(sid)
    if R.digest(rebuilt) != R.digest(packet):
        problems.append('PACKET_NOT_REPRODUCIBLE')

    # index coverage over unique predictions, and mapping integrity
    indices = [p['prediction_index'] for p in packet['predictions']]
    rows = review['judgements']
    if [r['prediction_index'] for r in rows] != sorted(indices):
        problems.append('JUDGEMENT_INDEX_COVERAGE')
    if len({p['event'] for p in packet['predictions']}) != len(packet['predictions']):
        problems.append('UNIQUE_PREDICTION_TEXT_NOT_UNIQUE')
    for arm, assigns in mapping['assignments'].items():
        for a in assigns:
            if a['unique_index'] not in indices:
                problems.append(f'MAPPING_BAD_UNIQUE_INDEX {arm}')
            if packet['predictions'][a['unique_index']]['prediction_index'] != a['unique_index']:
                problems.append(f'MAPPING_INDEX_MISMATCH {arm}')
        if mapping['statuses'][arm] != 'READY' and assigns:
            problems.append(f'FAILED_ANSWER_HAS_ASSIGNMENTS {arm}')

    for row in rows:
        try:
            check_judgement(row, packet)
        except Exception as exc:
            problems.append(f'JUDGEMENT_{row["prediction_index"]}_{exc}')
            continue
        if row['classification'] == 'MATCH':
            if row.get('match_scope') not in SCOPES:
                problems.append(f'MATCH_SCOPE {row["prediction_index"]}')
            book = {g['id']: g for g in packet['gold']}
            if row.get('match_scope') == 'diagnosis_confirmed' and \
                    not any(book[g]['category'] == 'diagnosis' for g in row['gold_event_ids']):
                problems.append(f'DIAGNOSIS_SCOPE_WITHOUT_DIAGNOSIS_GOLD {row["prediction_index"]}')

    # duplicate-hit limit: one gold event can bind at most one prediction per (patient, arm)
    score = independent_score(packet['gold'], rows)
    for arm, assigns in mapping['assignments'].items():
        arm_rows = [{**rows[a['unique_index']], 'prediction_index': a['prediction_index']} for a in assigns]
        arm_score = independent_score(packet['gold'], arm_rows)
        used = Counter(arm_score['matched'].values())
        if any(v > 1 for v in used.values()):
            problems.append(f'DUPLICATE_HIT {arm}')
        if arm_score['tp'] > len(packet['gold']):
            problems.append(f'TP_EXCEEDS_GOLD {arm}')
    return {'study_id': sid, 'unique_predictions': len(packet['predictions']),
            'gold_events': len(packet['gold']), 'tp': score['tp'],
            'problems': problems, 'status': 'OK' if not problems else 'BROKEN'}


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
