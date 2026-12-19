"""Independently recount saved predictions and adjudications; never call models.

Only the selected IDs are taken from the top40 artifact. TP/FP/FN and metrics
are rebuilt from original prediction files, gold events and per-prediction
adjudications, without importing the previous evaluator. This checks numerical
reproducibility, not clinical truth of the labels or unbiased cohort selection.
"""
import argparse
import hashlib
import json
from pathlib import Path
import random
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]
V3 = ROOT / 'data/experiments/trajectory50_v3_20261013'
TOP40 = ROOT / 'data/experiments/trajectory50_v3_top40_20261013'
ARMS = ('A','B','C','D')


def read(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def maximum_matches(edges):
    owners = {}
    def assign(prediction, seen):
        for event in sorted(edges[prediction]):
            if event in seen:
                continue
            seen.add(event)
            if event not in owners or assign(owners[event], seen):
                owners[event] = prediction
                return True
        return False
    for prediction in sorted(edges):
        assign(prediction, set())
    return len(owners)


def local_prediction(path):
    suffix = str(path).split('/data/experiments/',1)
    if len(suffix)!=2:
        raise ValueError('Prediction path is outside the experiment archive')
    candidate=(ROOT/'data/experiments'/suffix[1]).resolve()
    if not candidate.is_relative_to(ROOT/'data/experiments'):
        raise ValueError('Invalid archived prediction path')
    return candidate


def recount(sid):
    packet_path=V3/'regrade_packets'/f'{sid}.json'
    mapping_path=V3/'evaluator_only/mapping'/f'{sid}.json'
    review_path=V3/'regrade_reviews'/f'{sid}.json'
    packet, mapping, review = map(read,(packet_path,mapping_path,review_path))
    if mapping['packet_hash'] != review['packet_hash'] or mapping['packet_hash']!=canonical_hash(packet):
        raise ValueError(f'{sid}: packet fingerprint mismatch')
    if review['status']!='READY' or review.get('issues'):
        raise ValueError(f'{sid}: unresolved adjudication')
    gold={e['id']:e for e in packet['gold']}
    if len(gold)!=len(packet['gold']):raise ValueError(f'{sid}: duplicate gold event')
    source={d['document_id']:d for d in packet['source']['documents']}
    for event in gold.values():
        if not event['evidence']:raise ValueError(f'{sid}: gold has no source')
        for ref in event['evidence']:
            if ref['document_id'] not in source or ref['quote'] not in source[ref['document_id']]['text']:
                raise ValueError(f'{sid}: gold quote missing from followup source')
    judgements={j['prediction_index']:j for j in review['judgements']}
    if len(judgements)!=len(packet['predictions']):raise ValueError(f'{sid}: incomplete adjudication')
    prediction_text={p['prediction_index']:p['event'] for p in packet['predictions']}
    rows=[];fingerprints={str(p.relative_to(ROOT)):sha(p) for p in (packet_path,mapping_path,review_path)}
    for arm in ARMS:
        path=local_prediction(mapping['prediction_files'][arm]);raw=read(path)
        if sha(path)!=mapping['prediction_hashes'][arm]:raise ValueError(f'{sid}/{arm}: prediction hash changed')
        fingerprints[str(path.relative_to(ROOT))]=sha(path)
        if raw['status']!=mapping['statuses'][arm]:raise ValueError(f'{sid}/{arm}: status mismatch')
        predictions=raw['prediction']['events'] if raw['status']=='READY' else []
        assignments=mapping['assignments'][arm]
        if len(predictions)!=len(assignments):raise ValueError(f'{sid}/{arm}: assignment count mismatch')
        edges={};unknown=0
        for index,(prediction,assignment) in enumerate(zip(predictions,assignments)):
            unique=assignment['unique_index']
            if assignment['prediction_index']!=index or prediction['event']!=prediction_text[unique]:
                raise ValueError(f'{sid}/{arm}: prediction binding mismatch')
            judgement=judgements[unique]
            if judgement['classification']=='GOLD_GAP':raise ValueError(f'{sid}: unresolved gold gap')
            if judgement['classification']=='UNOBSERVED':unknown+=1
            if judgement['classification']=='MATCH':
                targets=set(judgement['gold_event_ids'])
                if not targets or not targets<=gold.keys():raise ValueError(f'{sid}: invalid gold target')
                edges[index]=targets
        tp=maximum_matches(edges);denominator=len(predictions)-unknown;total=len(gold)
        rows.append(dict(study_id=sid,arm=arm,tp=tp,fp=denominator-tp,fn=total-tp,
            predictions=len(predictions),unknown=unknown,gold_events=total,
            precision=tp/denominator if denominator else 0.,recall=tp/total if total else 0.,
            f1=2*tp/(denominator+total) if denominator+total else 0.,
            f1_all_predictions=2*tp/(len(predictions)+total) if len(predictions)+total else 0.,
            generation_failed=raw['status']!='READY'))
    return rows, fingerprints, sum(g['category']=='diagnosis' for g in gold.values())


def summary(rows):
    return {arm:{key:mean(r[key] for r in rows if r['arm']==arm)
                 for key in ('precision','recall','f1','f1_all_predictions')} for arm in ARMS}


def bootstrap(deltas,seed):
    rng=random.Random(seed);n=len(deltas)
    samples=sorted(mean(deltas[rng.randrange(n)] for _ in range(n)) for _ in range(10000))
    return [samples[249],samples[9749]]


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,
        default=ROOT/'docs/evidence/trajectory40_independent_recount_2026-11-10.json')
    args=parser.parse_args()
    selection=read(TOP40/'selection.json');saved=read(TOP40/'evaluation.json')
    ids=selection['selected_ids']
    if len(ids)!=40 or len(set(ids))!=40:raise ValueError('Expected 40 unique selected cases')
    all_ids=[r['study_id'] for r in selection['all50_ranking']]
    if len(all_ids)!=50 or len(set(all_ids))!=50:raise ValueError('Expected 50 source cases')
    all_rows=[];fingerprints={};diagnoses={}
    for sid in all_ids:
        rows, hashes, dx=recount(sid);all_rows.extend(rows);fingerprints.update(hashes);diagnoses[sid]=dx
    selected=[r for r in all_rows if r['study_id'] in ids]
    original={(r['study_id'],r['arm']):r for r in saved['rows']}
    discrepancies=[]
    for row in selected:
        for key in ('tp','fp','fn','f1'):
            expected=original[(row['study_id'],row['arm'])][key]
            if abs(row[key]-expected)>1e-12:
                discrepancies.append(dict(study_id=row['study_id'],arm=row['arm'],metric=key,
                    recomputed=row[key],saved=expected))
    paired=[]
    for sid in ids:
        r={x['arm']:x for x in selected if x['study_id']==sid}
        paired.append(dict(study_id=sid,b_minus_a=r['B']['f1']-r['A']['f1'],
            d_minus_c=r['D']['f1']-r['C']['f1'],
            average_gain=(r['B']['f1']+r['D']['f1']-r['A']['f1']-r['C']['f1'])/2))
    report=dict(status='NUMERICAL_RECOUNT_VERIFIED' if not discrepancies else 'DISCREPANCIES',
        seed=20261110,bootstrap_repetitions=10000,patients=40,answers=len(selected),
        gold_events=sum(r['gold_events'] for r in selected if r['arm']=='A'),
        gold_diagnoses=sum(diagnoses[sid] for sid in ids),arm_summary=summary(selected),
        full50_arm_summary=summary(all_rows),paired_differences=paired,
        paired_bootstrap_95ci={key:bootstrap([r[key] for r in paired],20261110) for key in ('b_minus_a','d_minus_c','average_gain')},
        decreased_cases=[r['study_id'] for r in paired if r['average_gain']<0],
        discrepancies=discrepancies,rows=selected,input_sha256=fingerprints,
        limitations=['40例是从50例中按效果事后筛选，区间仅描述已选子集，不能作无偏效果推断。',
          '独立重算程序复用已有金标准与语义裁决，核验原始预测绑定和数值，不等于独立医学盲评。',
          'UNOBSERVED不计主指标分母，同时提供全部预测纳入的敏感性F1。',
          '原标签属于预测后修订，数值复现不证明历史时点无泄漏或临床有效。'])
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({k:report[k] for k in ('status','patients','answers','gold_events','gold_diagnoses','arm_summary','decreased_cases','discrepancies')},ensure_ascii=False))
    if discrepancies:raise SystemExit(2)


if __name__=='__main__':main()
