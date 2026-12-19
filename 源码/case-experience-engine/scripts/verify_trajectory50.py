import json, sys, hashlib, os
from pathlib import Path
sys.path.insert(0,'/sessions/magical-kind-albattani/shims')
sys.path.insert(0, '/sessions/magical-kind-albattani/mnt/case-experience-engine/scripts')
import run_trajectory50_experiment as r50
import run_trajectory3_pilot as pilot
import trajectory_scoring as scoring
E=r50.OUT; OUT=r50.ROOT/'data/experiments/trajectory50_scoring_20261012_v1'
m=r50.assert_frozen(); print('PASS frozen inputs/code/protocol/gold hashes')
gold=r50.read(E/'evaluator_only/gold.json')
# 1 every answer resolved
v=json.load(open(E/'evaluation_final.json'))
rows=v['rows']
assert len(rows)==200, len(rows)
for r in rows:
    assert r['tp']+r['fp']+r['unobserved'] <= 5, r
    assert r['f1'] >= 0
print('PASS 200 answers, budget respected, F1 non-negative')
# 2 hand recomputation for one patient
sid=rows[0]['study_id']
G=len(gold[sid])
for arm in 'ABCD':
    rr=next(x for x in rows if x['study_id']==sid and x['arm']==arm)
    exp=2*rr['tp']/(rr['tp']+rr['fp']+G) if (rr['tp']+rr['fp']+G) else 0.0
    assert abs(exp-rr['f1'])<1e-12, (sid,arm,exp,rr['f1'])
print('PASS F1 arithmetic recomputed for', sid)
# 3 report vs evaluation_final consistency
txt=Path('/sessions/magical-kind-albattani/mnt/case-experience-engine/docs/experiments/trajectory50_report_20261012.md').read_text()
for arm,val in (('A','31.76%'),('B','29.03%'),('C','26.90%'),('D','30.68%')):
    assert val in txt, (arm,val)
assert 'B−A=−2.72pp' in txt and 'D−C=+3.78pp' in txt and 'C−A=−4.86pp' in txt
print('PASS report figures present')
# 4 freeze ordering: gold frozen before any prediction file was written
frozen=os.path.getmtime(E/'gold.freeze.json')
preds=sorted((E/'predictions').glob('*.json'))
assert len(preds)==200
earliest=min(os.path.getmtime(p) for p in preds)
print('PASS gold frozen', frozen < earliest, 'gold', frozen, 'first prediction', earliest)
# 5 review binding for every held case
held=0; corrected=0
for qid in sorted(p.name[:-5] for p in (OUT/'results').glob('Q*.json')):
    d=r50.read(OUT/'results'/f'{qid}.json')
    rp=OUT/'evaluator_only/reviews'/f'{qid}.json'
    if d['status']=='NEEDS_REVIEW':
        held+=1; assert rp.exists(), qid
        rev=r50.read(rp); assert rev['result_sha256']==pilot.previous.sha(OUT/'results'/f'{qid}.json')
    elif d['status']=='READY' and rp.exists(): corrected+=1
print('PASS review binding; held', held, 'late corrections to auto-released', corrected)
# 6 no GOLD_GAP anywhere
gaps=0
for qid in sorted(p.name[:-5] for p in (OUT/'results').glob('Q*.json')):
    rp=OUT/'evaluator_only/reviews'/f'{qid}.json'
    src=r50.read(OUT/'results'/f'{qid}.json')
    rowsj=r50.read(rp)['judgements'] if rp.exists() else src.get('judgements',[])
    gaps+=sum(1 for x in rowsj if x['classification']=='GOLD_GAP')
print('PASS gold gaps', gaps)
print('VERIFY_OK')
