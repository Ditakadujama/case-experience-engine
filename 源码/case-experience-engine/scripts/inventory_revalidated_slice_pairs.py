"""Inventory retained clinical pairs under current source and prerequisite checks."""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0,STAGE+'/src')
from case_experience.applicability import comparison_topics,enforce_requirements,validate_comparison
from case_experience.engine import followup_events
from case_experience.models import Applicability,BuildRequest,GroundedApplicability,PastCase,Plan,Timeline
from case_experience.temporal import event_payload,snapshot_hash,split


def read(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    os.umask(0o077)
    root=Path(OUTPUT);root.mkdir(mode=0o700,exist_ok=False)
    stats=Counter();rows=[];seen=set();rejections=[]
    names=('04_applicability.json','raw_timelines.json','03_reranked_cases.json','01_case_plan.json','00_question.json')
    for saved in sorted(root.parent.rglob('04_applicability.json')):
        trace=saved.parent
        if trace.parent.parent.name=='combined-remediation-116-v2' and not (trace/'answer_response.json').is_file():
            continue
        if not all((trace/name).is_file() for name in names):
            continue
        checks=read(saved)
        if not isinstance(checks,list) or not checks:
            continue
        stats['traces_with_comparisons']+=1
        try:
            plan=Plan.model_validate(read(trace/'01_case_plan.json'))
            query=read(trace/'00_question.json')
            request=BuildRequest.model_validate({k:v for k,v in query.items() if k!='use_case'})
            candidates={c['case_id']:c for c in read(trace/'03_reranked_cases.json')}
            timelines={t['case_id']:t for t in read(trace/'raw_timelines.json')}
        except Exception as exc:
            stats['invalid_trace_'+type(exc).__name__]+=1
            continue
        hashes={name:sha(trace/name) for name in names}
        for saved_check in checks:
            if not saved_check.get('usable') or saved_check.get('fatal_mismatch') or not saved_check.get('eligible_topics'):
                continue
            stats['original_usable_pairs']+=1
            try:
                case=PastCase.model_validate(candidates[saved_check['case_id']])
                timeline=Timeline.model_validate(timelines[case.case_id])
                assert timeline.dataset=='clinical' and timeline.raw_source_snapshot
                assert timeline.case_id==case.case_id and timeline.patient_id==case.patient_id
                assert case.patient_id not in {request.query_patient_id,*request.excluded_patient_ids}
                past,future=split(timeline,case.anchor_time,allow_retrospective=True)
                assert snapshot_hash(past)==case.snapshot_hash
                original=Applicability.model_validate(saved_check)
                comparison=GroundedApplicability(case_id=case.case_id,topic_comparisons=original.topic_comparisons)
                bound=validate_comparison(comparison,request,{'past_state':[event_payload(e,case.anchor_time) for e in past]},comparison_topics(plan))
                checked=enforce_requirements(bound,plan)
                checked.eligible_topics=[topic for topic in checked.eligible_topics if topic in original.eligible_topics]
                if not checked.usable or not checked.eligible_topics or checked.fatal_mismatch:
                    stats['no_longer_eligible']+=1
                    continue
                selected=followup_events(future,case.anchor_time,{goal.value for goal in plan.case_goals},plan.time_horizons)
                if not selected:
                    stats['no_permitted_followup']+=1
                    continue
                signature=[request.doctor_question,request.query_patient_id,request.query_anchor_time.isoformat(),
                           case.patient_id,case.anchor_time.isoformat()]
                identity=hashlib.sha256(json.dumps(signature,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                if identity in seen:
                    stats['repeated_case_query_anchors']+=1
                    continue
                seen.add(identity)
                labels=re.findall(r'(?:^|_)((?:LQ|LP|Q)\d+)(?=_|$)',trace.name)
                rows.append({'sample':labels[0] if labels else trace.name,'trace':str(trace),'case_id':case.case_id,
                             'patient_id':case.patient_id,'anchor':case.anchor_time.isoformat(),
                             'eligible_topics':checked.eligible_topics,'verified_applicability':checked.model_dump(mode='json'),
                             'all_future_event_count':len(future),'goal_horizon_event_count':len(selected),
                             'source_file_sha256':hashes})
            except Exception as exc:
                stats['pair_rejected_'+type(exc).__name__]+=1
                rejections.append({'trace':str(trace),'case_id':saved_check.get('case_id'),'error_type':type(exc).__name__})
        assert hashes=={name:sha(trace/name) for name in names}
    private=root/'eligible_pairs.private.json'
    private.write_text(json.dumps({'candidate_stage':STAGE,'rows':rows},indent=2))
    (root/'rejections.private.json').write_text(json.dumps(rejections,indent=2))
    summary={'status':'FINISHED','counts':dict(stats),'unique_eligible_pairs_with_followup':len(rows),
             'inventory_sha256':sha(private),'model_calls':False,'live_database_reads':False,'clinical_validation':False,
             'scope':'retained model judgments, current source binding and prerequisite closure'}
    (root/'summary.json').write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary))


if __name__=='__main__':
    main()
