"""Freeze saved comparable case/query pairs for a separately labelled Slice audit.

This does not relax the three-patient gate or publish an experience bundle.
Run on the server, injecting STAGE, REPLAY_ROOT and OUTPUT_ROOT.
"""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0,STAGE+'/src')
from case_experience.engine import followup_events
from case_experience.models import Plan,Timeline,PastCase
from case_experience.temporal import split,comparison_time

os.umask(0o077)
roots=[Path(root) for root in globals().get('REPLAY_ROOTS',())]
if not roots:
    roots=[Path(REPLAY_ROOT)]
output=Path(OUTPUT_ROOT)
output.mkdir(mode=0o700,exist_ok=False)
counts=Counter();rows=[];per_query=[];distinct=set()
traces=sorted(path for root in roots for path in (root/'traces').iterdir() if path.is_dir())
for trace in traces:
    names=('04_applicability.json','raw_timelines.json','03_reranked_cases.json','01_case_plan.json','00_question.json')
    if not all((trace/name).is_file() for name in names):continue
    saved={name:json.loads((trace/name).read_text()) for name in names}
    checks=saved['04_applicability.json']
    if isinstance(checks,dict) and checks.get('skipped'):continue
    if not isinstance(checks,list):checks=checks['cases']
    timelines={row['case_id']:row for row in saved['raw_timelines.json']}
    cases={row['case_id']:row for row in saved['03_reranked_cases.json']}
    plan=Plan.model_validate(saved['01_case_plan.json'])
    query=saved['00_question.json']
    labels=re.findall(r'(?:^|_)((?:LQ|Q)\d+)(?=_|$)',trace.name)
    sample=labels[0] if labels else trace.name.split('_')[2]
    local=Counter();seen=set()
    fingerprints={name:hashlib.sha256((trace/name).read_bytes()).hexdigest() for name in names}
    for check in checks:
        if not check.get('usable') or check.get('fatal_mismatch') or not check.get('eligible_topics'):continue
        case_id=check['case_id']
        if case_id not in cases or case_id not in timelines:continue
        case=PastCase.model_validate(cases[case_id])
        assert case.patient_id!=query['query_patient_id'] and case.patient_id not in seen
        seen.add(case.patient_id)
        timeline=Timeline.model_validate(timelines[case_id])
        past,future=split(timeline,case.anchor_time,allow_retrospective=True)
        assert all(comparison_time(event)>case.anchor_time for event in future)
        selected=followup_events(future,case.anchor_time,set(plan.case_goals),plan.time_horizons)
        identity=(query['doctor_question'],query['query_patient_id'],query['query_anchor_time'],
                  case.patient_id,case.anchor_time.isoformat())
        if identity in distinct:
            counts['repeated_case_query_anchors']+=1
            continue
        distinct.add(identity)
        local['usable_case_query_pairs']+=1
        local['usable_pairs_with_later_events']+=bool(future)
        local['usable_pairs_with_goal_horizon_followup']+=bool(selected)
        rows.append({'sample':sample,'trace':str(trace),'case_id':case_id,'patient_id':case.patient_id,
            'anchor':case.anchor_time.isoformat(),'eligible_topics':check['eligible_topics'],
            'all_future_event_count':len(future),'goal_horizon_event_count':len(selected),
            'source_file_sha256':fingerprints})
    counts['queries_with_applicability']+=1
    counts.update(local)
    if local:per_query.append({'sample':sample,**dict(local)})
private=output/'eligible_pairs.private.json'
private.write_text(json.dumps({'candidate_stage':STAGE,'rows':rows},indent=2))
summary={'status':'FINISHED','counts':dict(counts),'per_query_counts':per_query,
    'inventory_sha256':hashlib.sha256(private.read_bytes()).hexdigest(),
    'scope':'saved comparable pairs with actual parsed times and requested goal/horizon; not a successful bundle or clinical adjudication'}
(output/'summary.json').write_text(json.dumps(summary,indent=2))
print(json.dumps(summary))
