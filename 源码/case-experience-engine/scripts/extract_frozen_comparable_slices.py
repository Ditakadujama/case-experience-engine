"""Extract standalone Slices from every frozen eligible pair with valid follow-up.

No bundle or answer is produced. This stage audit cannot relax the normal
three-patient gate. Failed batches remain in the declared ten-pair inventory.
"""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
import httpx
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.engine import current_input,bounded_events,followup_events,validate_slice,units_from
from case_experience.event_selection import select_events,is_critical,fit_future_inputs
from case_experience.models import AnswerRequest,Plan,PastCase,Timeline,SliceBatch
from case_experience.provider import Models
from case_experience.temporal import BoundaryError,split,snapshot_hash

root=Path(globals().get('OUTPUT_ROOT',Path(__file__).resolve().parent))
attempt=int(globals().get('ATTEMPT',0))
os.umask(0o077)
os.chdir('/data/case-experience-engine')
inventory=Path(globals().get('INVENTORY','/data/.ce-remediation-20261111/frozen-usable-slice-inventory-v1/eligible_pairs.private.json'))
all_rows=json.loads(inventory.read_text())['rows']
rows=[row for row in all_rows if row['goal_horizon_event_count']>0]
assert len(rows)==globals().get('EXPECTED_PAIRS',10)
already_verified=globals().get('ALREADY_VERIFIED')
skipped_count=0
if already_verified:
    verified_path=Path(already_verified)
    verified_sha=hashlib.sha256(verified_path.read_bytes()).hexdigest()
    assert verified_sha==json.loads((verified_path.parent/'summary.json').read_text())['details_sha256']
    verified={entry['case_query_anchor_hash'] for entry in json.loads(verified_path.read_text())
              if entry['status']=='SUMMARY_SOURCE_BOUND'}
    missing=[]
    for row in rows:
        question=json.loads((Path(row['trace'])/'00_question.json').read_text())
        identity=[question['doctor_question'],question['query_patient_id'],question['query_anchor_time'],row['patient_id'],row['anchor']]
        key=hashlib.sha256(json.dumps(identity,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        if key not in verified:missing.append(row)
    skipped_count=len(rows)-len(missing)
    rows=missing
concurrency=globals().get('CONCURRENCY',2)
settings=Settings.load().model_copy(update={'runs_dir':root/'traces'})
protocol={'inventory_sha256':hashlib.sha256(inventory.read_bytes()).hexdigest(),
          'planned_case_query_pairs':len(rows),'candidate_stage':STAGE,
          'selection':'all inventoried comparable pairs with goal/horizon follow-up; no success-based selection',
          'scope':'standalone evidence stage only; no completed build, bundle, final answer or clinical acceptance',
          'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
protocol.update(concurrency=concurrency,already_source_bound_pairs=skipped_count)
if already_verified:
    protocol.update(already_verified_inventory_sha256=verified_sha,
                    selection='all inventoried comparable pairs with permitted follow-up and without an existing verified Slice')
protocol['resume_attempt']=attempt
protocol_path=root/('protocol.json' if not attempt else f'resume_protocol_{attempt}.json')
with protocol_path.open('x') as stream:json.dump(protocol,stream,indent=2)

async def main():
    semaphore=asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=Models(settings,http)
        async def work(index,row):
            async with semaphore:
                label=f'S{index:03d}'
                checkpoint=root/(label+'.result.json')
                if checkpoint.is_file():
                    previous=json.loads(checkpoint.read_text())
                    assert previous['sample']==label
                    return previous
                trace=Trace(settings.runs_dir,label+(f'_R{attempt}' if attempt else ''),settings)
                result={'sample':label,'query_sample':row['sample'],'status':'FAILED',
                        'scope':'standalone comparable-case Slice; not a usable multi-patient bundle'}
                try:
                    source=Path(row['trace'])
                    for filename,digest in row['source_file_sha256'].items():
                        assert hashlib.sha256((source/filename).read_bytes()).hexdigest()==digest
                    def read(name):return json.loads((source/(name+'.json')).read_text())
                    req=AnswerRequest.model_validate(read('00_question'))
                    req=req.model_copy(update={'request_id':label})
                    plan=Plan.model_validate(read('01_case_plan'))
                    case=next(PastCase.model_validate(item) for item in read('03_reranked_cases')
                              if item['case_id']==row['case_id'])
                    timeline=next(Timeline.model_validate(item) for item in read('raw_timelines')
                                  if item['case_id']==row['case_id'])
                    check=next(item for item in read('04_applicability') if item['case_id']==row['case_id'])
                    if row.get('verified_applicability'):
                        check=row['verified_applicability']
                    assert check['usable'] and not check['fatal_mismatch'] and check['eligible_topics']
                    assert case.patient_id==timeline.patient_id and case.patient_id!=req.query_patient_id
                    past,future=split(timeline,case.anchor_time,allow_retrospective=True)
                    assert snapshot_hash(past)==case.snapshot_hash
                    goals={goal.value for goal in plan.case_goals}
                    permitted=followup_events(future,case.anchor_time,goals,plan.time_horizons)
                    selection=select_events(permitted,case.anchor_time,focus=plan.focus)
                    allowed_ids={event.event_id for event in permitted}
                    excluded=[{'event_id':event.event_id,'selected':False,'critical':is_critical(event),
                               'reason':'outside_requested_horizon_or_goal'} for event in future
                              if event.event_id not in allowed_ids]
                    coverage={**selection['coverage'],'all_future_total':len(future),
                        'omitted_critical_event_ids':selection['coverage']['omitted_critical_event_ids']+
                            [event['event_id'] for event in excluded if event['critical']]}
                    if coverage['omitted_critical_event_ids']:
                        coverage['warning']='部分关键后续事件未进入输入；遗漏不能解释为正常。'
                    payload={'case_id':case.case_id,'anchor_time':case.anchor_time.isoformat(),
                        'past_state':bounded_events(past,case.anchor_time,past=True),
                        'future_events':selection['events'],'future_coverage':coverage,
                        'complete_through':(timeline.event_complete_through or timeline.complete_through).isoformat(),
                        'topic_comparisons':check['topic_comparisons'],'comparable_topics':check['eligible_topics'],
                        'topics_by_goal':{goal:[rule.topic for rule in plan.comparison_requirements
                            if goal in rule.goals and rule.topic in check['eligible_topics']] for goal in goals}}
                    audits={case.case_id:{'coverage':coverage,'decisions':selection['decisions']+excluded}}
                    request={**current_input(req),'plan':plan.model_dump(mode='json'),'cases':[payload]}
                    fit_future_inputs([request],audits,settings.max_input_chars)
                    trace.save('00_question',req);trace.save('01_case_plan',plan)
                    trace.save('raw_timelines',[timeline]);trace.save('future_selection_audit',audits)
                    trace.save('source_proof',{'parent_trace':str(source),'file_sha256':row['source_file_sha256'],
                                             'past_snapshot_matched':True,'applicability_reused_frozen':True})
                    if not payload['future_events']:raise BoundaryError('完整输入预算内没有后续事件')
                    async with asyncio.timeout(180):
                        batch=await models.call('evidence',request,SliceBatch,trace)
                        assert len(batch.cases)==1 and batch.cases[0].case_id==case.case_id
                        try:validate_slice(batch.cases[0],payload,goals)
                        except BoundaryError as exc:
                            feedback={case.case_id:str(exc)}
                            details={case.case_id:getattr(exc,'details',None)}
                            trace.save('validation_feedback',{'code':str(exc),'details':details})
                            batch=await models.call('evidence',{**request,
                                'validation_feedback':feedback,'validation_details':details,
                                'previous_output':batch.model_dump(mode='json'),
                                'correction_instruction':'修正引用校验错误。每条经验必须含 future_events 中的事件，不得把 Anchor 前的风险信号当作随后发生的风险。仅有 Past 的内容移到 limitations。不要补造事实或引用。'},SliceBatch,trace)
                            assert len(batch.cases)==1 and batch.cases[0].case_id==case.case_id
                            validate_slice(batch.cases[0],payload,goals)
                    if coverage['omitted_count'] or coverage['all_future_total']>coverage['total']:
                        batch.cases[0].limitations.append(coverage['warning'] or '部分后续记录未纳入；遗漏不代表正常。')
                    units=units_from(batch.cases,{case.case_id:payload})
                    trace.save('05_case_evidence',batch.cases)
                    trace.save('evidence_units',{'case_evidence_units':units})
                    result.update(status='EXTRACTED',evidence_slices=1,evidence_units=len(units),
                                  original_support='UNVERIFIED',selected_followup_events=len(payload['future_events']))
                except Exception as exc:
                    result['error_type']=type(exc).__name__
                    if isinstance(exc,BoundaryError):trace.save('failure',{'code':str(exc)})
                trace.save('standalone_result',result)
                (root/(label+'.result.json')).write_text(json.dumps(result,indent=2))
                print(json.dumps(result),flush=True)
                return result
        results=await asyncio.gather(*(work(index,row) for index,row in enumerate(rows,1)))
    summary={'status':'FINISHED','planned_pairs':len(rows),'completed_pairs':len(results),
             'already_source_bound_pairs':skipped_count,
             'statuses':dict(Counter(row['status'] for row in results)),
             'extracted_slices':sum(row.get('evidence_slices',0) for row in results),
             'evidence_units':sum(row.get('evidence_units',0) for row in results),
             'scope':protocol['scope']}
    (root/'summary.json').write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary),flush=True)

try:
    asyncio.run(main())
except Exception as exc:
    result={'status':'FAILED','error_type':type(exc).__name__}
    (root/'summary.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result),flush=True)
