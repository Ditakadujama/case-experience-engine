"""Independent recomputation of the v3 four-arm result.

Matching is re-enumerated (no scorer helpers). UNOBSERVED is excluded from the
primary precision denominator and included in a labelled sensitivity variant.
Diagnosis claims are split by match_scope so a process/treatment match can never
be reported as "the model predicted the new diagnosis".
"""
import argparse
import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import repair_trajectory50 as R  # noqa: E402
import v3_pipeline as P  # noqa: E402
from reaudit_trajectory50 import independent_score  # noqa: E402

V3 = P.V3
ARMS = ('A', 'B', 'C', 'D')
SEED = 20261013


def load_all():
    manifest = R.read(R.ORIGINAL / 'manifest.json')
    data = {}
    for patient in manifest['patients']:
        sid = patient['study_id']
        packet = R.read(V3 / 'regrade_packets' / f'{sid}.json')
        mapping = R.read(V3 / 'evaluator_only/mapping' / f'{sid}.json')
        review = R.read(V3 / 'regrade_reviews' / f'{sid}.json')
        if review['packet_hash'] != R.digest(packet) or review['status'] != 'READY' or review.get('issues'):
            raise ValueError(f'REVIEW_NOT_READY {sid}')
        data[sid] = (packet, mapping, review)
    return manifest, data


def arm_rows(packet, mapping, review, arm):
    rows = review['judgements']
    if mapping['statuses'][arm] != 'READY':
        return None
    return [{**rows[a['unique_index']], 'prediction_index': a['prediction_index']}
            for a in mapping['assignments'][arm]]


def score_case(packet, mapping, review, arm):
    gold = packet['gold']
    book = {g['id']: g for g in gold}
    rows = arm_rows(packet, mapping, review, arm)
    if rows is None:                                  # generation failure -> 0, denominator kept
        return {'status': 'GENERATION_FAILED', 'tp': 0, 'fp': 0, 'fn': len(gold), 'unobserved': 0,
                'verifiable': 0, 'predictions': 0, 'f1': 0.0, 'f1_all': 0.0,
                'diagnosis_confirmed': 0, 'diagnosis_category_hits': 0, 'non_diagnosis_hits': 0,
                'process_only_on_diagnosis': 0, 'matched': {}, 'order_pairs': 0, 'order_correct': 0,
                'hit_categories': {}}
    score = independent_score(gold, rows)
    unknown = sum(r['classification'] == 'UNOBSERVED' for r in rows)
    n = len(rows) - unknown
    by_index = {r['prediction_index']: r for r in rows}
    cats = Counter(book[g]['category'] for g in score['matched'].values())
    dx_conf = sum(1 for i, g in score['matched'].items()
                  if by_index[i].get('match_scope') == 'diagnosis_confirmed' and book[g]['category'] == 'diagnosis')
    dx_cat = cats.get('diagnosis', 0)
    proc_dx = sum(1 for i, g in score['matched'].items()
                  if by_index[i].get('match_scope') == 'process_only' and book[g]['category'] == 'diagnosis')
    ordered = sorted(((i, book[g]['event_date']) for i, g in score['matched'].items()))
    pairs = [1 for x in range(len(ordered)) for y in range(x + 1, len(ordered))
             if ordered[x][1] != ordered[y][1]]
    correct = sum(1 for x in range(len(ordered)) for y in range(x + 1, len(ordered))
                  if ordered[x][1] != ordered[y][1] and ordered[x][1] < ordered[y][1])
    return {'status': 'READY', 'tp': score['tp'], 'fp': n - score['tp'], 'fn': len(gold) - score['tp'],
            'unobserved': unknown, 'verifiable': n, 'predictions': len(rows),
            'f1': 2 * score['tp'] / (n + len(gold)) if n + len(gold) else 0.0,
            'f1_all': 2 * score['tp'] / (len(rows) + len(gold)) if len(rows) + len(gold) else 0.0,
            'diagnosis_confirmed': dx_conf, 'diagnosis_category_hits': dx_cat,
            'non_diagnosis_hits': score['tp'] - dx_cat, 'process_only_on_diagnosis': proc_dx,
            'matched': score['matched'], 'order_pairs': len(pairs), 'order_correct': correct,
            'hit_categories': dict(cats)}


def bootstrap(values, rng, draws=10000):
    samples = sorted(sum(rng.choice(values) for _ in values) / len(values) for _ in range(draws))
    return [samples[249], samples[9749]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=V3 / 'evaluation.json')
    args = parser.parse_args()
    manifest, data = load_all()
    patients = [p['study_id'] for p in manifest['patients']]
    rows = []
    for sid in patients:
        packet, mapping, review = data[sid]
        for arm in ARMS:
            value = score_case(packet, mapping, review, arm)
            rows.append({'study_id': sid, 'arm': arm, 'gold_events': len(packet['gold']), **value})
    by_patient = defaultdict(dict)
    for r in rows:
        by_patient[r['study_id']][r['arm']] = r

    arms = {}
    for arm in ARMS:
        group = [r for r in rows if r['arm'] == arm]
        assert len(group) == 50
        hits = Counter()
        for r in group:
            hits.update(r['hit_categories'])
        arms[arm] = {'f1': sum(r['f1'] for r in group) / 50,
                     'f1_all_predictions_sensitivity': sum(r['f1_all'] for r in group) / 50,
                     'tp': sum(r['tp'] for r in group), 'fp': sum(r['fp'] for r in group),
                     'fn': sum(r['fn'] for r in group), 'unobserved': sum(r['unobserved'] for r in group),
                     'verifiable': sum(r['verifiable'] for r in group),
                     'diagnosis_confirmed': sum(r['diagnosis_confirmed'] for r in group),
                     'diagnosis_category_hits': sum(r['diagnosis_category_hits'] for r in group),
                     'non_diagnosis_hits': sum(r['non_diagnosis_hits'] for r in group),
                     'process_only_on_diagnosis': sum(r['process_only_on_diagnosis'] for r in group),
                     'generation_failed': sum(1 for r in group if r['status'] == 'GENERATION_FAILED'),
                     'order_pairs': sum(r['order_pairs'] for r in group),
                     'order_correct': sum(r['order_correct'] for r in group),
                     'hit_categories': dict(hits)}
    gold_diagnoses = sum(1 for sid in patients for g in data[sid][0]['gold'] if g['category'] == 'diagnosis')
    gold_total = sum(len(data[sid][0]['gold']) for sid in patients)

    paired = defaultdict(list)
    net_hits = {}
    for pair, left, right in (('B-A', 'A', 'B'), ('D-C', 'C', 'D'), ('C-A', 'A', 'C')):
        for sid in patients:
            paired[pair].append(by_patient[sid][right]['f1'] - by_patient[sid][left]['f1'])
        tp_delta = [by_patient[sid][right]['tp'] - by_patient[sid][left]['tp'] for sid in patients]
        dx_delta = [by_patient[sid][right]['diagnosis_confirmed'] - by_patient[sid][left]['diagnosis_confirmed'] for sid in patients]
        nd_delta = [by_patient[sid][right]['non_diagnosis_hits'] - by_patient[sid][left]['non_diagnosis_hits'] for sid in patients]
        net_hits[pair] = {'net_total': sum(tp_delta), 'net_diagnosis_confirmed': sum(dx_delta),
                          'net_non_diagnosis': sum(nd_delta),
                          'more_hits_patients': sum(1 for x in tp_delta if x > 0),
                          'equal_hits_patients': sum(1 for x in tp_delta if x == 0),
                          'fewer_hits_patients': sum(1 for x in tp_delta if x < 0)}
    paired['interaction'] = [by_patient[s]['D']['f1'] - by_patient[s]['C']['f1']
                             - by_patient[s]['B']['f1'] + by_patient[s]['A']['f1'] for s in patients]
    paired['B-A_diagnosis_hits'] = [by_patient[s]['B']['diagnosis_confirmed'] - by_patient[s]['A']['diagnosis_confirmed'] for s in patients]
    paired['D-C_diagnosis_hits'] = [by_patient[s]['D']['diagnosis_confirmed'] - by_patient[s]['C']['diagnosis_confirmed'] for s in patients]
    paired['B-A_diagnosis_category_hits'] = [by_patient[s]['B']['diagnosis_category_hits'] - by_patient[s]['A']['diagnosis_category_hits'] for s in patients]
    paired['D-C_diagnosis_category_hits'] = [by_patient[s]['D']['diagnosis_category_hits'] - by_patient[s]['C']['diagnosis_category_hits'] for s in patients]
    rng = random.Random(SEED)
    contrasts = {name: {'mean': sum(v) / len(v), 'bootstrap95': bootstrap(v, rng),
                        'resampling_unit': 'patient', 'intervals_unadjusted_for_multiple_comparisons': True,
                        'number_of_contrasts': len(paired)}
                 for name, v in paired.items()}

    decomposition = {}
    for pair, left, right in (('B-A', 'A', 'B'), ('D-C', 'C', 'D')):
        hit_effect = []; denom_effect = []
        for sid in patients:
            l, r = by_patient[sid][left], by_patient[sid][right]
            g = l['gold_events']; nl = l['tp'] + l['fp']; nr = r['tp'] + r['fp']
            hit_effect.append(2 * (r['tp'] - l['tp']) / (nl + g) if nl + g else 0.0)
            denom_effect.append((2 * r['tp'] / (nr + g) if nr + g else 0.0)
                                - (2 * r['tp'] / (nl + g) if nl + g else 0.0))
        decomposition[pair] = {'extra_hits': sum(hit_effect) / 50, 'denominator_change': sum(denom_effect) / 50,
                               'total': sum(hit_effect) / 50 + sum(denom_effect) / 50}

    newly = {}
    for pair, left, right in (('B-A', 'A', 'B'), ('D-C', 'C', 'D')):
        gained = Counter(); lost = Counter()
        for sid in patients:
            book = {g['id']: g for g in data[sid][0]['gold']}
            lh = set(by_patient[sid][left]['matched'].values())
            rh = set(by_patient[sid][right]['matched'].values())
            for g in rh - lh:
                gained[f"{book[g]['category']}: {book[g]['event'][:60]}"] += 1
            for g in lh - rh:
                lost[f"{book[g]['category']}: {book[g]['event'][:60]}"] += 1
        newly[pair] = {'gold_events_gained_in_right': dict(gained.most_common()),
                       'gold_events_lost_in_right': dict(lost.most_common())}

    ceilings = {'recall_ceiling_mean_min5_over_G': sum(min(5, len(data[s][0]['gold'])) / len(data[s][0]['gold'])
                                                       for s in patients) / 50,
                'theoretical_f1_ceiling_mean': sum(2 * min(5, len(data[s][0]['gold']))
                                                   / (min(5, len(data[s][0]['gold'])) + len(data[s][0]['gold']))
                                                   for s in patients) / 50,
                'definitions': {'recall_ceiling_mean_min5_over_G': '5条预算下可达召回上限的平均值（只与真实事件数有关）',
                                'theoretical_f1_ceiling_mean': '假设5条预测全部命中且全部可核验时的F1上限',
                                'note': '两者不同，不能互换使用'}}
    value = {'status': 'READY_WITH_POST_PREDICTION_LABEL_REVISION_CAVEAT', 'patients': 50, 'answers': 200,
             'gold_events': gold_total, 'gold_diagnoses': gold_diagnoses,
             'unique_predictions_adjudicated': sum(len(data[s][0]['predictions']) for s in patients),
             'classifications': dict(Counter(r['classification'] for s in patients
                                             for r in data[s][2]['judgements'])),
             'arm_summary': arms, 'contrasts': contrasts, 'f1_decomposition': decomposition,
             'net_hits': net_hits, 'newly_matched_gold_events': newly, 'ceilings': ceilings,
             'unresolved_scores': 0, 'rows': rows,
             'limitations': [
                 'Gold revised after forecasts; the label revision was blind to predictions but the lead review was not. Not a pristine pre-registered validation.',
                 'Model-assisted annotation and adjudication; not a doctor review.',
                 'Contrasts are unadjusted for multiple comparisons.',
                 'Historical experience coverage is short (median 3 days); per user scope not repaired this round.']}
    R.write(args.output, value)
    print(json.dumps({k: value[k] for k in ('arm_summary', 'contrasts', 'net_hits', 'ceilings')},
                     ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
