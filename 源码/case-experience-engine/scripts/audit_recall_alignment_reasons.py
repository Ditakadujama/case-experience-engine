"""Summarize actual saved alignment reasons without exporting clinical facts."""
from collections import Counter
import json
from pathlib import Path

root=Path('/data/.ce-remediation-20261111/normal-recall-artifacts-recovery-v1')
summary=json.loads((root/'summary.json').read_text())
assert summary['status']=='VERIFIED'
trace=root/'traces'/summary['trace_id']
response=json.loads((trace/'matcher_recall.json').read_text())
decisions={row['case_id']:row['reason'] for row in response['candidate_decisions']}
out={}
for group in ['returned','no_problem_or_trajectory_coverage','outside_top_k']:
    pairs=Counter();reasons=Counter();problems=Counter();case_reasons=Counter();cases=0
    for row in response['alignment_audit']:
        if decisions[row['case_id']]!=group:continue
        cases+=1;seen=set()
        alignment=row['alignment']
        for step in alignment.get('path',[]):
            for pair in step.get('pairs',[]):
                pairs[pair['status']]+=1
                reasons.update(pair.get('reasons',[]));seen.update(pair.get('reasons',[]))
        for item in alignment['problem_comparison']['items']:
            problems[item['status']]+=1
            seen.update(item.get('uncertainties',[]))
        case_reasons.update(seen)
    out[group]={'cases':cases,'path_pair_statuses':dict(pairs),'path_reason_counts':dict(reasons),
                'problem_statuses':dict(problems),'cases_with_reason':dict(case_reasons)}
print(json.dumps({'groups':out,'scope':'one actual saved query; engine reason labels only, not clinical adjudication or corpus quality metrics'},ensure_ascii=False))
