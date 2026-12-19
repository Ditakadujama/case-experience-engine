from datetime import datetime
import json
import hashlib
import stat

import pytest

from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.demo import DemoModels,sample_request
from case_experience.engine import Engine
from case_experience.evaluation import evaluate,research_arms,retrieve_controls
from case_experience.summary_source import parse_summary,ZONE
from case_experience.temporal import BoundaryError,make_past
from test_summary_source import record
from test_pipeline import engine,settings


@pytest.mark.parametrize('changed',[False,True])
async def test_live_research_uses_matcher_and_checks_retrospective_source_version(tmp_path,changed):
    timelines={}
    cases=[]
    for pid in ['H1','H2','SYN_CURRENT','EXCLUDED']:
        timeline=parse_summary(record(pid));timelines[timeline.case_id]=timeline
        cases.append(make_past(timeline,datetime(2026,1,1,tzinfo=ZONE),allow_retrospective=True))
    class Raw:
        async def get(self,case_id):
            value=timelines[case_id].model_copy(deep=True)
            if changed and value.patient_id=='H2':value.events[0].text+=' changed'
            return value
    class Matcher:
        called=False
        async def search(self,req,plan,trace):
            self.called=True
            assert req.analysis_scope=='retrospective_summary' and plan is None
            trace.diagnostics.update(candidates=len(cases))
            return cases
    settings=Settings(mode='live',source_kind='icu_summary',runs_dir=tmp_path/'runs')
    engine=Engine(settings,None,Raw(),DemoModels());engine.retriever=Matcher()
    req=sample_request('总结病情');req.query_patient_id='SYN_CURRENT';req.excluded_patient_ids=['EXCLUDED']
    trace=Trace(settings.runs_dir,req.request_id,settings)
    controls=await retrieve_controls(engine,req,trace)
    assert engine.retriever.called and engine.index is None
    assert len(controls)==(1 if changed else 2)
    assert all(item['past'] and item['future'] for item in controls)
    assert all(datetime.fromisoformat(event['occurred_at'])<=datetime.fromisoformat(item['anchor_time'])
               for item in controls for event in item['past'])
    rejections=json.loads((trace.path/'research_control_rejections.json').read_text())
    assert len(rejections)==int(changed)
    if changed:assert rejections[0]['reason']=='SOURCE_VERSION_CHANGED'


async def test_research_controls_do_not_downgrade_strict_historical_summary(tmp_path):
    engine=Engine(Settings(mode='live',source_kind='icu_summary',runs_dir=tmp_path),None,None,DemoModels())
    class Forbidden:
        async def search(self,*args):raise AssertionError('Strict summary cannot reach recall')
    engine.retriever=Forbidden();req=sample_request();req.analysis_scope='strict_historical'
    with pytest.raises(BoundaryError):await retrieve_controls(engine,req,engine.trace(req))


async def test_one_case_does_not_become_a_self_mapped_wrong_future(engine,settings):
    req=sample_request('总结今日病情');response=await engine.build(req)
    controls=(await retrieve_controls(engine,req,engine.trace(req)))[:1]
    arms,mapping=research_arms(req,response,settings.runs_dir/response.trace_id,control_records=controls)
    assert arms['B']['CASE_EXPERIENCE'] and arms['D']['CASE_EXPERIENCE']
    assert 'CASE_EXPERIENCE' not in arms['E'] and mapping=={}


async def test_technical_evaluation_freezes_actual_knowledge_and_omits_doctor_materials(engine,settings,tmp_path):
    class Fixed:
        calls=0
        async def retrieve(self,*args,**kwargs):
            self.calls+=1
            return {'status':'READY','knowledge':['合成固定知识快照'],'sources':[],
                    'five_layer_trace_complete':False,'limitations':[]}
    fixed=Fixed();engine.fixed_retriever=fixed
    req=sample_request('总结今日病情')
    req.fixed_knowledge=[];req.retrieve_fixed_knowledge=True
    root=tmp_path/'evaluation'
    report=await evaluate(engine,[{'request':req.model_dump(mode='json'),'category':'summary','dataset':'synthetic'}],root)
    assert fixed.calls==1 and not report['clinician_materials_generated']
    assert not any((root/name).exists() for name in ['clinician_ratings.csv','blind_answers.json','arm_key.json'])
    for path in (root/'question_000').glob('*_input.json'):
        data=json.loads(path.read_text())
        assert data['FIXED_KNOWLEDGE']==['合成固定知识快照']
        assert data['FIXED_KNOWLEDGE_STATUS']=='READY'
        assert stat.S_IMODE(path.stat().st_mode)==0o600
    manifest=json.loads((root/'question_000/manifest.json').read_text())
    assert manifest['arm_conditions']['C']=='CASE_UNAVAILABLE_FALLBACK'


async def test_unavailable_wrong_future_is_not_executed_as_a_fake_control(engine,settings,tmp_path):
    original=engine.models.call;calls=[]
    async def model(stage,*args,**kwargs):
        calls.append(stage);return await original(stage,*args,**kwargs)
    engine.models.call=model
    engine.index.search=lambda *args:[]
    req=sample_request('总结今日病情')
    root=tmp_path/'evaluation'
    report=await evaluate(engine,[{'request':req.model_dump(mode='json'),'category':'summary'}],root,execute=True)
    assert calls.count('reasoner')==4 and report['answers_executed']==4
    assert json.loads((root/'question_000/E_output.json').read_text())['status']=='NOT_RUN'
    result=json.loads((root/'question_000/A_output.json').read_text())
    payload=json.loads((root/'question_000/A_input.json').read_text())
    assert (settings.runs_dir/result['trace_id']/'manifest.json').is_file()
    assert result['input_sha256']==hashlib.sha256(json.dumps(payload,ensure_ascii=False,default=str).encode()).hexdigest()


async def test_evaluation_keeps_existing_evidence_before_any_model_call(engine,tmp_path):
    root=tmp_path/'evaluation';root.mkdir()
    original=b'original failed result\n'
    (root/'failure.json').write_bytes(original)
    async def forbidden(*args,**kwargs):
        raise AssertionError('No model call or overwrite is allowed')
    engine.build=forbidden
    with pytest.raises(ValueError,match='已有材料'):
        await evaluate(engine,[{'request':sample_request().model_dump(mode='json'),'category':'summary'}],root,execute=True)
    assert (root/'failure.json').read_bytes()==original


@pytest.mark.parametrize('correction_fails',[False,True])
async def test_evaluation_saves_exact_guarded_draft_and_keeps_correction_failures(engine,settings,tmp_path,correction_fails):
    from case_experience.models import AnswerDraft,Guard
    from case_experience.adapters import ServiceError
    original=engine.models.call
    drafts={};guard_inputs={}
    async def model(stage,payload,schema,trace,**kwargs):
        if stage=='reasoner':
            count=drafts.get(trace.trace_id,0)+1;drafts[trace.trace_id]=count
            if count==2 and correction_fails:raise ServiceError('sensitive input must not appear in result')
            return AnswerDraft(answer='initial draft' if count==1 else 'corrected draft')
        if stage=='guard':
            guard_inputs.setdefault(trace.trace_id,[]).append(payload['DRAFT'])
            return Guard(patient_fact_unsupported=payload['DRAFT']=='initial draft',case_fact_unsupported=False,
                         case_causality_overreach=False,case_probability_overreach=False,
                         case_overrides_fixed_knowledge=False)
        return await original(stage,payload,schema,trace,**kwargs)
    engine.models.call=model
    engine.index.search=lambda *args:[]
    root=tmp_path/'evaluation'
    await evaluate(engine,[{'request':sample_request('总结今日病情').model_dump(mode='json'),'category':'summary'}],root,execute=True)
    for arm in 'ABCD':
        result=json.loads((root/f'question_000/{arm}_output.json').read_text())
        trace=settings.runs_dir/result['trace_id']
        assert json.loads((trace/'13_final_answer.json').read_text())==result
        assert (trace/'00_question.json').is_file() and (trace/'10_final_input.json').is_file()
        assert json.loads((trace/'11_draft_answer.json').read_text())['answer']=='initial draft'
        assert not result['case_enhanced']
        if correction_fails:
            assert result['status']=='FAILED' and result['answer'] is None
            assert result['failure_stage']=='reasoner_correction'
            assert 'sensitive input' not in json.dumps(result)
            assert not (trace/'12_guard_after_correction.json').exists()
        else:
            assert result['status']=='READY' and result['corrected']
            assert result['answer']==json.loads((trace/'11_corrected_answer.json').read_text())['answer']
            assert guard_inputs[result['trace_id']][-1]==result['answer']
            assert not any(json.loads((trace/'12_guard_after_correction.json').read_text()).values())
