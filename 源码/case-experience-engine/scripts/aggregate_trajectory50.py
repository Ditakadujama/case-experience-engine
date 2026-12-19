"""Aggregate the 50-patient experiment with the reviewer layer applied uniformly.

The frozen scorer only consults evaluator reviews for answers it held. Reviewer
corrections to auto-released answers must count too, so this script applies the
review layer to every answer, validates it exactly like the frozen scorer does,
and then reuses the frozen scoring arithmetic unchanged.
"""
import argparse
import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_trajectory3_pilot as pilot
import run_trajectory50_experiment as r50
import score_trajectory_experiment as scorer

EXPERIMENT = r50.OUT
DEFAULT_OUT = r50.ROOT / 'data/experiments/trajectory50_scoring_20261012_v1'
ARMS = ('A', 'B', 'C', 'D')
read = r50.read


def validated_review(out_dir, qid, case, result):
    path = out_dir / 'evaluator_only/reviews' / f'{qid}.json'
    if not path.exists():
        return None
    review = read(path)
    if not review.get('reviewer') or not review.get('reason'):
        raise ValueError(f'UNBOUND_OR_UNEXPLAINED_REVIEW {qid}')
    if review['result_sha256'] != pilot.previous.sha(out_dir / 'results' / f'{qid}.json'):
        raise ValueError(f'REVIEW_NOT_BOUND_TO_THIS_RESULT {qid}')
    rows = review['judgements']
    scoring = sys.modules['trajectory_scoring']
    scoring.index_rows(rows, [p['prediction_index'] for p in case['predictions']])
    ids = {g['id'] for g in case['gold']}
    for row in rows:
        pilot.Judgement.model_validate(row)
        if not set(row['gold_event_ids']) <= ids:
            raise ValueError(f'REVIEW_UNKNOWN_GOLD_ID {qid}')
        if row['classification'] == 'MATCH':
            pilot.verify_citations(row['evidence'], case['source']['documents'])
            if scoring.contradictory_match_reason(row['reason']):
                raise ValueError(f'REVIEW_MATCH_REASON_CONTRADICTS_MATCH {qid}')
        else:
            scoring.validate_nonmatches(dict(judgements=[{k: v for k, v in row.items() if k != 'gold_event_ids'}]),
                                        [row['prediction_index']], case['source'])
    return {'status': 'READY', 'judgements': rows, 'review_holds': [], 'adjudicated': True,
            'reviewer': review['reviewer'], 'review_reason': review['reason']}


def resolve(out_dir, qid, case, result):
    review = validated_review(out_dir, qid, case, result)
    if result['status'] == 'GENERATION_FAILED':
        return None, None
    if review is not None:
        return review, 'reviewed'
    if result['status'] == 'READY':
        return result, 'auto_released'
    if result.get('review_holds'):
        raise ValueError(f'UNRESOLVED_REVIEW_LEFT {qid}')
    return result, 'auto_released'


def aggregate(out_dir):
    cases, identities = scorer.load_cases(EXPERIMENT)
    manifest = read(EXPERIMENT / 'manifest.json')
    cohort = [p['study_id'] for p in manifest['patients']]
    rows = []; counters = Counter(); gaps = []
    for qid in sorted(cases):
        case = cases[qid]; identity = identities[qid]
        path = out_dir / 'results' / f'{qid}.json'
        if not path.exists():
            raise ValueError(f'NOT_SCORED {qid}')
        result = read(path)
        if result.get('input_hash') != pilot.base.digest(case):
            raise ValueError(f'GRADING_RESULT_BOUND_TO_DIFFERENT_INPUT {qid}')
        resolved, origin = resolve(out_dir, qid, case, result)
        if resolved is None:
            value = pilot.score(case['gold'], [], case['generation_status'])
            counters['generation_failed'] += 1
            size = 0
        else:
            scoring = sys.modules['trajectory_scoring']
            scoring.index_rows(resolved['judgements'], [p['prediction_index'] for p in case['predictions']])
            for row in resolved['judgements']:
                if row['classification'] == 'GOLD_GAP':
                    gaps.append({'blind_id': qid, 'prediction_index': row['prediction_index'],
                                 'reason': row['reason']})
            value = scoring.score_checked(case['gold'], resolved)
            size = len(resolved['judgements'])
            counters[origin] += 1
        # category of each matched gold event lets course and diagnosis effects be separated
        book = {g['id']: g for g in case['gold']}
        matched_ids = set(value['matched'].values())
        diagnosis_hits = sum(1 for gid in matched_ids if book[gid]['category'] == 'diagnosis')
        gold_diagnoses = sum(1 for g in case['gold'] if g['category'] == 'diagnosis')
        rows.append({**identity, 'blind_id': qid, 'status': result['status'], 'origin': origin,
                     'judgements': size, 'diagnosis_hits': diagnosis_hits,
                     'gold_events': len(case['gold']), 'gold_diagnoses': gold_diagnoses, **value,
                     'ceiling': (min(5, len(case['gold'])) / len(case['gold'])) if case['gold'] else 0.0})
    patients = sorted({r['study_id'] for r in rows})
    arms = {}
    for arm in ARMS:
        subset = [r for r in rows if r['arm'] == arm]
        arms[arm] = {'f1': sum(r['f1'] for r in subset) / len(subset),
                     'tp': sum(r['tp'] for r in subset), 'fp': sum(r['fp'] for r in subset),
                     'fn': sum(r['fn'] for r in subset), 'unobserved': sum(r['unobserved'] for r in subset),
                     'verifiable_predictions': sum(r['tp'] + r['fp'] for r in subset),
                     'diagnosis_hits': sum(r['diagnosis_hits'] for r in subset),
                     'gold_events': sum(r['gold_events'] for r in subset),
                     'generation_failed': sum(1 for r in subset if r['status'] == 'GENERATION_FAILED'),
                     'order_correct': sum(r['order_correct'] for r in subset),
                     'order_pairs': sum(r['order_pairs'] for r in subset)}
    deltas = {'B-A': arms['B']['f1'] - arms['A']['f1'], 'D-C': arms['D']['f1'] - arms['C']['f1'],
              'C-A': arms['C']['f1'] - arms['A']['f1'], 'interaction': arms['D']['f1'] - arms['C']['f1'] - arms['B']['f1'] + arms['A']['f1'],
              'B-A_tp': arms['B']['tp'] - arms['A']['tp'], 'D-C_tp': arms['D']['tp'] - arms['C']['tp'],
              'B-A_unobserved': arms['B']['unobserved'] - arms['A']['unobserved'],
              'D-C_unobserved': arms['D']['unobserved'] - arms['C']['unobserved'],
              'B-A_fp': arms['B']['fp'] - arms['A']['fp'], 'D-C_fp': arms['D']['fp'] - arms['C']['fp']}
    paired = defaultdict(list)
    for sid in patients:
        s = {a: next(r for r in rows if r['study_id'] == sid and r['arm'] == a) for a in ARMS}
        paired['B-A'].append(s['B']['f1'] - s['A']['f1'])
        paired['D-C'].append(s['D']['f1'] - s['C']['f1'])
        paired['C-A'].append(s['C']['f1'] - s['A']['f1'])
        paired['interaction'].append((s['D']['f1'] - s['C']['f1']) - (s['B']['f1'] - s['A']['f1']))
        paired['D-C_diagnosis_hits'].append(s['D']['diagnosis_hits'] - s['C']['diagnosis_hits'])
        paired['B-A_diagnosis_hits'].append(s['B']['diagnosis_hits'] - s['A']['diagnosis_hits'])
    rng = random.Random(20261013)
    intervals = {}
    for name, values in paired.items():
        samples = sorted(sum(rng.choice(values) for _ in values) / len(values) for _ in range(10000))
        intervals[name] = {'mean': sum(values) / len(values), 'bootstrap95': [samples[249], samples[9749]],
                           'resampling_unit': 'patient'}
    # shift-share: how much of a paired F1 change is extra hits versus a changed denominator
    decomposition = {}
    for pair, left, right in (('B-A', 'A', 'B'), ('D-C', 'C', 'D')):
        hit_effect = []; denominator_effect = []
        for sid in patients:
            l = next(r for r in rows if r['study_id'] == sid and r['arm'] == left)
            r = next(r for r in rows if r['study_id'] == sid and r['arm'] == right)
            g = l['gold_events']
            n_l = l['tp'] + l['fp']; n_r = r['tp'] + r['fp']
            hit_effect.append(2 * (r['tp'] - l['tp']) / (n_l + g) if n_l + g else 0.0)
            denominator_effect.append((2 * r['tp'] / (n_r + g) if n_r + g else 0.0)
                                      - (2 * r['tp'] / (n_l + g) if n_l + g else 0.0))
        decomposition[pair] = {'extra_hits': sum(hit_effect) / len(hit_effect),
                               'denominator_change': sum(denominator_effect) / len(denominator_effect),
                               'total': sum(hit_effect) / len(hit_effect) + sum(denominator_effect) / len(denominator_effect),
                               'note': 'positive denominator_change means unobserved shifts removed false alarms from the precision denominator'}
    changes = []
    for sid in patients:
        s = {a: next(r for r in rows if r['study_id'] == sid and r['arm'] == a) for a in ARMS}
        for left, right in (('A', 'B'), ('C', 'D')):
            changes.append({'study_id': sid, 'pair': f'{right}-{left}',
                            'tp_change': s[right]['tp'] - s[left]['tp'],
                            'unobserved_change': s[right]['unobserved'] - s[left]['unobserved'],
                            'fp_change': s[right]['fp'] - s[left]['fp'],
                            'f1_change': s[right]['f1'] - s[left]['f1']})
    coverage = [d for p in manifest['patients'] for d in p['history_followup_days'].values()]
    return {'patients': len(patients), 'answers': len(rows), 'metric': 'patient_equal_weight_key_event_F1',
            'arms': arms, 'deltas': deltas, 'paired_bootstrap': intervals,
            'f1_decomposition': decomposition,
            'review': {'auto_released': counters['auto_released'], 'reviewed': counters['reviewed'],
                       'generation_failed': counters['generation_failed'],
                       'unresolved': 0},
            'label_gaps': gaps, 'recall_ceiling': sum(r['ceiling'] for r in rows) / len(rows),
            'history_coverage_days': {'min': min(coverage), 'median': sorted(coverage)[len(coverage) // 2],
                                      'max': max(coverage), 'share_le_3_days':
                                      sum(1 for c in coverage if c <= 3) / len(coverage)},
            'rows': sorted(rows, key=lambda r: (r['study_id'], r['arm'])),
            'pair_changes': changes,
            'scope': 'fifty_patient_paired_ablation_conditional_on_frozen_experience_pack'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--output', type=Path, default=EXPERIMENT / 'evaluation_final.json')
    args = parser.parse_args()
    value = aggregate(args.output_dir)
    r50.write(args.output, value)
    print(json.dumps({'arms': value['arms'], 'deltas': value['deltas'], 'review': value['review'],
                      'recall_ceiling': value['recall_ceiling'],
                      'history_coverage_days': value['history_coverage_days'],
                      'label_gaps': len(value['label_gaps'])}, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
