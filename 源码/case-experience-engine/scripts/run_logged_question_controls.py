"""Durable 116-question engineering replay, with no knowledge lookup or doctor files.

Uses normal candidate build/recall/model/Guard components. The frozen input is
date-aligned retrospective data and the fixed-knowledge condition is empty;
neither this experiment nor its automatic results establish clinical acceptance.
"""
import asyncio
from collections import Counter
from dataclasses import replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0,MATCHER_STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
sys.path.insert(0,STAGE+'/src')
import httpx
from clinical_matcher.app import create_app as create_matcher
from clinical_matcher.config import Settings as MatcherSettings
from case_experience.app import create_app
from case_experience.adapters import MatcherClient
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.evaluation import research_arms,retrieve_controls
from case_experience.models import BuildRequest,BuildResponse,AnswerDraft,Guard
from case_experience.run_manifest import export_run_manifest,write_private


def read(path):return json.loads(path.read_text())


def encoded(payload):return json.dumps(payload,ensure_ascii=False,default=str,separators=(',',':'))


def digest(payload):return hashlib.sha256(encoded(payload).encode()).hexdigest()


def keep(path,payload):
    if path.exists():assert read(path)==payload
    else:write_private(path,payload)


def summarize(root,planned,status):
    questions=[read(p) for p in root.glob('L[QP]*/question_result.json')]
    arms=[read(p) for p in root.glob('L[QP]*/?_result.private.json')]
    report={'status':status,'planned_questions':planned,'completed_questions':len(questions),
        'question_statuses':dict(Counter(q['status'] for q in questions)),
        'build_statuses':dict(Counter(q.get('build_status','NOT_AVAILABLE') for q in questions)),
        'arm_results':len(arms),'arm_statuses':dict(Counter(a['status'] for a in arms)),
        'case_enhanced_answers':sum(bool(a.get('case_enhanced')) for a in arms),
        'knowledge_calls':False,'clinician_materials_generated':False,'clinical_validation':False,
        'g6_acceptance':'NOT_ESTABLISHED','fixed_knowledge_condition':'EMPTY_USER_REQUESTED_KNOWLEDGE_PAUSE',
        'scope':'date-aligned retrospective engineering replay of real logged questions; no verified contemporaneous state'}
    write_private(root/'summary.json',report)
    return report


async def main():
    os.umask(0o077);os.chdir('/data/case-experience-engine')
    root=Path(__file__).resolve().parent
    lock=(root/'runner.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    parent=root.parent/globals().get('CORPUS_DIRECTORY','logged-question-contexts-v1')
    source=parent/'cases.private.json'
    expected=read(parent/'summary.json')['cases_sha256']
    assert hashlib.sha256(source.read_bytes()).hexdigest()==expected
    expected_questions=globals().get('EXPECTED_QUESTIONS',116)
    entries=read(source)
    assert len(entries)==expected_questions and all(e['status']=='PREPARED' for e in entries)
    assert len({e['request']['query_patient_id'] for e in entries})<=100
    settings=Settings.load().model_copy(update={'runs_dir':root/'traces','max_timeout_ms':300000})
    keep(root/'protocol.json',{'questions':len(entries),'patients':len({e['request']['query_patient_id'] for e in entries}),'source_cases_sha256':expected,
        'candidate_stage':STAGE,'matcher_stage':MATCHER_STAGE,'build_budget_ms':300000,
        'answer_budget_ms':settings.answer_timeout_ms,'model_concurrency':settings.concurrency,
        'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'selection':'all frozen corpus inputs, no success-based stopping','corpus_directory':parent.name,
        'knowledge_calls':False,'clinician_materials_generated':False,
        'fixed_knowledge_condition':'EMPTY_USER_REQUESTED_KNOWLEDGE_PAUSE',
        'anchor_convention':'recorded calendar date 00:00+08:00; original question timezone unknown',
        'clinical_validation':False,'strict_historical_prediction':False})
    snapshot=root.parent/'isolated-vector-snapshot-v1/index'
    assert read(snapshot.parent/'summary.json')['status']=='FINISHED'
    ms=replace(MatcherSettings.load(Path('/data/clinical-trajectory-matcher')),qdrant_path=snapshot,qdrant_url='')
    app=create_app(settings);engine=app.state.engine;matcher=create_matcher(ms)
    class NoKnowledge:
        async def retrieve(self,*args,**kwargs):raise AssertionError('KNOWLEDGE_CALL_FORBIDDEN')
    engine.fixed_retriever=NoKnowledge()
    arm_limit=asyncio.Semaphore(3)
    async with app.router.lifespan_context(app),httpx.AsyncClient(
            transport=httpx.ASGITransport(app=matcher),base_url='http://127.0.0.1',
            trust_env=False,timeout=settings.http_timeout_seconds) as http:
        # Intentionally omit matcher lifespan: it interrupts unfinished shared jobs.
        engine.retriever.matcher=MatcherClient(settings,http)
        for entry in entries:
            directory=root/entry['sample'];directory.mkdir(mode=0o700,exist_ok=True)
            if (directory/'question_result.json').exists():continue
            phase='build';begin=perf_counter()
            try:
                req=BuildRequest.model_validate(entry['request'])
                assert hashlib.sha256(req.model_dump_json().encode()).hexdigest()==entry['request_sha256']
                assert not req.retrieve_fixed_knowledge and req.fixed_knowledge==[]
                keep(directory/'request.private.json',entry)
                if (directory/'build_result.private.json').exists():
                    response=BuildResponse.model_validate(read(directory/'build_result.private.json'))
                else:
                    async with asyncio.timeout(340):response=await engine.build(req)
                    keep(directory/'build_result.private.json',response.model_dump(mode='json'))
                trace_path=settings.runs_dir/response.trace_id
                assert read(trace_path/'09_fixed_knowledge.json')==[]
                phase='controls'
                controls=None
                if response.status!='READY':
                    control_path=directory/'controls.private.json'
                    if control_path.exists():controls=read(control_path)
                    else:
                        trace=engine.trace(req)
                        try:
                            async with asyncio.timeout(420):controls=await retrieve_controls(engine,req,trace)
                        except Exception as exc:
                            controls=[];trace.save('control_failure',{'type':type(exc).__name__})
                        keep(control_path,controls)
                        keep(directory/'control_trace.json',{'trace_id':trace.trace_id})
                arms,mapping=research_arms(req,response,trace_path,control_records=controls,compact_controls=True)
                conditions={arm:('NO_FIXED_BASELINE' if arm=='A' else
                    'WRONG_FUTURE_CONTROL' if arm=='E' and mapping else 'UNAVAILABLE_NO_DERANGEMENT' if arm=='E' else
                    'CASE_BUNDLE' if arm=='C' and 'CASE_EXPERIENCE' in payload else 'CASE_UNAVAILABLE_FALLBACK' if arm=='C' else
                    'NAIVE_HISTORY' if arm=='B' and 'CASE_EXPERIENCE' in payload else
                    'PAST_ONLY' if arm=='D' and 'CASE_EXPERIENCE' in payload else 'HISTORY_UNAVAILABLE_FALLBACK')
                    for arm,payload in arms.items()}
                assert all(payload['CURRENT_PATIENT']==arms['A']['CURRENT_PATIENT'] and payload['FIXED_KNOWLEDGE']==[] for payload in arms.values())
                keep(directory/'arm_manifest.private.json',{'conditions':conditions,'wrong_future_mapping':mapping,
                    'input_sha256':{arm:digest(payload) for arm,payload in arms.items()},'build_trace_id':response.trace_id})
                for arm,payload in arms.items():keep(directory/(arm+'_input.private.json'),payload)
                export_run_manifest(trace_path,settings,source_root=Path(STAGE))
                phase='answers'
                async def answer(arm,payload):
                    output=directory/(arm+'_result.private.json')
                    if output.exists():
                        result=read(output);assert result['input_sha256']==digest(payload)
                        return result
                    result={'arm':arm,'condition':conditions[arm],'input_sha256':digest(payload),
                            'status':'NOT_RUN','answer':None,'case_enhanced':False}
                    if conditions[arm]=='UNAVAILABLE_NO_DERANGEMENT':
                        result['reason']='No cross-patient future derangement available';keep(output,result);return result
                    async with arm_limit:
                        trace=Trace(settings.runs_dir,entry['sample']+'_ARM_'+arm,settings)
                        trace.save('00_question',req);trace.save('10_final_input',payload)
                        stage='reasoner';started=perf_counter()
                        try:
                            async with asyncio.timeout(settings.answer_timeout_ms/1000):
                                draft=await engine.models.call('reasoner',payload,AnswerDraft,trace,reasoner=True,compact_json=True)
                                trace.save('11_draft_answer',draft);stage='guard'
                                guard=await engine.models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                                trace.save('12_guard',guard);corrected=not guard.passed()
                                if corrected:
                                    stage='reasoner_correction'
                                    draft=await engine.models.call('reasoner',{**payload,'DRAFT':draft.answer,'GUARD_ERRORS':guard.model_dump()},AnswerDraft,trace,reasoner=True,compact_json=True)
                                    trace.save('11_corrected_answer',draft);stage='guard_correction'
                                    guard=await engine.models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                                    trace.save('12_guard_after_correction',guard)
                            result.update(status='READY' if guard.passed() else 'UNVERIFIED',answer=draft.answer if guard.passed() else None,
                                guard=guard.model_dump(),corrected=corrected,case_enhanced=arm=='C' and conditions[arm]=='CASE_BUNDLE' and guard.passed())
                        except Exception as exc:
                            result.update(status='FAILED',error_type=type(exc).__name__,failure_stage=stage)
                        result.update(trace_id=trace.trace_id,elapsed_ms=round((perf_counter()-started)*1000,3))
                        trace.save('13_final_answer',result);keep(output,result)
                        return result
                results=await asyncio.gather(*(answer(arm,payload) for arm,payload in arms.items()))
                result={'sample':entry['sample'],'status':'FINISHED','build_status':response.status,
                        'arm_statuses':dict(Counter(row['status'] for row in results)),
                        'case_enhanced_answers':sum(row['case_enhanced'] for row in results)}
            except Exception as exc:
                result={'sample':entry['sample'],'status':'FAILED','error_type':type(exc).__name__,'failure_phase':phase}
            result['elapsed_ms']=round((perf_counter()-begin)*1000,3)
            keep(directory/'question_result.json',result)
            print(json.dumps(result),flush=True)
            summarize(root,len(entries),'RUNNING')
    print(json.dumps(summarize(root,len(entries),'FINISHED')),flush=True)


asyncio.run(main())
