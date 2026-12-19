from datetime import datetime, timezone, timedelta
import httpx
import pytest
from case_experience.record_parser import parse_rows
from case_experience.ssh_transport import SSHGateway
from case_experience.config import Settings
from case_experience.models import Strict
from case_experience.provider import Models


def records():
    return [{'id':1,'operation_record':
        '病程记录-2026/01/01 09:00:00主治医师查房记录:患者仍需机械通气，给予抗感染治疗，今日氧合有所改善。'
        '讨论相关-2026/01/01 10:00:00讨论记录:不属于可用病程记录的行政文本。'
        '病程记录-2026/01/02 09:00:00日常病程记录:患者氧合下降，继续呼吸机治疗，目前病情需要密切观察。'}]


def test_original_timestamp_and_administrative_boundary():
    timeline, limitations=parse_rows('P',records())
    assert {e.available_at.day for e in timeline.events}=={1,2}
    assert all(e.time_basis=='document_timestamp' for e in timeline.events)
    assert any(e.kind=='treatment' for e in timeline.events)
    assert all('行政文本' not in e.text for e in timeline.events)
    assert limitations['time_basis']=='original_document_header'
    with pytest.raises(ValueError):parse_rows('P',[{'id':3,'operation_record':'病程记录-2026/01/01 09:00:00日常病程记录:2026-01-01 09:00'}])
    with pytest.raises(ValueError):parse_rows('P',[{'id':2,'visit_date':'2026-01-01','created_at':'2026-01-01','operation_record':'缺少文书时间的记录'}])


@pytest.mark.asyncio
async def test_context_latest_default_and_explicit_historical_cutoff():
    gateway=SSHGateway(Settings())
    async def get(_):return parse_rows('P',records())[0]
    gateway.get=get
    latest=await gateway.context('P')
    old=await gateway.context('P',anchor_time='2026-01-01T10:00:00+08:00')
    assert latest['query_anchor_time'].startswith('2026-01-02')
    assert '氧合下降' in latest['current_patient_key_context']['patient_summary']
    assert '氧合下降' not in old['current_patient_key_context']['patient_summary']
    with pytest.raises(ValueError):await gateway.context('P',anchor_time='2026-01-01T10:00:00')


@pytest.mark.asyncio
async def test_final_answer_accepts_ordinary_quotes_without_json_encoding():
    class Answer(Strict):answer:str
    class Trace:
        def save(self,*args):pass
    def handler(request):
        body=request.read().decode()
        assert '直接输出回答正文' in body
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'观察“氧合变化”，核对后续病程。'}}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result=await Models(Settings(llm_base='https://model.test',llm_min_interval=0),client).call('reasoner',{},Answer,Trace(),reasoner=True)
    assert result.answer=='观察“氧合变化”，核对后续病程。'


@pytest.mark.asyncio
async def test_json_fence_is_transport_format_only_and_schema_remains_strict():
    from case_experience.models import Plan
    class Trace:
        def save(self,*args):pass
    valid={'need_case_experience':False,'task_description':'无需病例','case_goals':[],'time_horizons':[],'focus':[],'case_utility_query':''}
    import json
    def handler(request):
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'```json\n'+json.dumps(valid)+'\n```'}}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        model=Models(Settings(llm_base='https://model.test',llm_min_interval=0),client)
        assert not (await model.call('planner',{},Plan,Trace())).need_case_experience
        valid['case_goals']=['TRAJECTORY']
        with pytest.raises(ValueError):await model.call('planner',{},Plan,Trace())


@pytest.mark.parametrize('configured,expected',[(4000,4000),(10000,6000)])
@pytest.mark.parametrize('finish',['stop','length'])
async def test_evidence_output_budget_is_recorded_and_truncated_json_stays_rejected(configured,expected,finish):
    import json
    from case_experience.models import SliceBatch
    from case_experience.adapters import ServiceError
    saved=[]
    class Trace:
        def save(self,name,value):saved.append((name,value))
    def handler(request):
        assert json.loads(request.content)['max_tokens']==expected
        return httpx.Response(200,json={'choices':[{'finish_reason':finish,'message':{'content':'{"cases":[]}'}}]})
    settings=Settings(llm_base='https://model.test',max_output_tokens=configured,llm_min_interval=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        model=Models(settings,client)
        if finish=='length':
            with pytest.raises(ServiceError,match='MODEL_OUTPUT_INCOMPLETE'):
                await model.call('evidence',{},SliceBatch,Trace())
        else:
            assert (await model.call('evidence',{},SliceBatch,Trace())).cases==[]
    recorded=[value['max_output_tokens'] for _,value in saved if 'max_output_tokens' in value]
    assert recorded and set(recorded)=={expected}


@pytest.mark.asyncio
async def test_evidence_correction_is_bounded_and_revalidated(tmp_path):
    from case_experience.demo import demo_timelines, sample_request, DemoModels
    from case_experience.index import SliceIndex
    from case_experience.adapters import LocalTimelineClient
    from case_experience.engine import Engine
    s=Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs',timeout_ms=10000)
    index=SliceIndex(s.data_dir/'demo-index.sqlite3')
    for t in demo_timelines(12):index.ingest(t)
    models=DemoModels();original=models.call;seen={}
    async def call(stage,payload,schema,trace,**kwargs):
        out=await original(stage,payload,schema,trace,**kwargs)
        if stage=='evidence':
            key=tuple(c['case_id'] for c in payload['cases']);seen[key]=seen.get(key,0)+1
            if seen[key]==1:out.cases[0].future_trajectory[0].event_refs=['NONEXISTENT_EVENT']
            else:assert 'validation_feedback' in payload
        return out
    models.call=call
    response=await Engine(s,index,LocalTimelineClient(index),models).build(sample_request())
    assert response.status=='READY'
    assert seen and set(seen.values())=={2}
    assert 'NONEXISTENT_EVENT' not in response.model_dump_json()


@pytest.mark.asyncio
async def test_missing_patient_is_distinct_from_missing_timestamp():
    gateway=SSHGateway(Settings())
    async def empty(op,params=None):return []
    gateway.call=empty
    with pytest.raises(ValueError,match='PATIENT_NOT_FOUND_IN_CURRENT_SOURCE'):
        await gateway.get('MISSING')
    async def undated(op,params=None):return [{'id':1,'operation_record':'没有记录时间的原始内容'}]
    gateway.call=undated
    with pytest.raises(ValueError,match='NO_TIMESTAMPED_ORIGINAL_PROGRESS_DOCUMENT'):
        await gateway.get('UNDATED')


@pytest.mark.asyncio
async def test_aggregate_disabled_goal_corrected_once_and_revalidated(tmp_path):
    from case_experience.demo import demo_timelines, sample_request, DemoModels
    from case_experience.index import SliceIndex
    from case_experience.adapters import LocalTimelineClient
    from case_experience.engine import Engine
    s=Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs',timeout_ms=10000)
    index=SliceIndex(s.data_dir/'demo-index.sqlite3')
    for t in demo_timelines(12):index.ingest(t)
    models=DemoModels();original=models.call;calls=[]
    async def call(stage,payload,schema,trace,**kwargs):
        out=await original(stage,payload,schema,trace,**kwargs)
        if stage=='aggregate':
            calls.append(payload)
            if len(calls)==1:out.response_patterns=[out.trajectory_branches[0].model_copy(deep=True)]
        return out
    models.call=call
    response=await Engine(s,index,LocalTimelineClient(index),models).build(sample_request())
    assert response.status=='READY'
    assert len(calls)==2 and calls[1]['validation_feedback']=='聚合包含未启用经验目标'
    assert response.case_experience_bundle.response_patterns==[]


def regression_engine(tmp_path,**overrides):
    from case_experience.demo import demo_timelines,DemoModels
    from case_experience.index import SliceIndex
    from case_experience.adapters import LocalTimelineClient
    from case_experience.engine import Engine
    s=Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs',timeout_ms=10000,**overrides)
    index=SliceIndex(s.data_dir/'demo-index.sqlite3')
    for t in demo_timelines(12):index.ingest(t)
    return Engine(s,index,LocalTimelineClient(index),DemoModels())


@pytest.mark.asyncio
async def test_scores_in_point_three_range_are_eligible_and_not_rescaled(tmp_path):
    from case_experience.demo import sample_request
    engine=regression_engine(tmp_path,rerank_min_score=.3);original=engine.models.rerank
    async def rerank(query,cases,trace):
        out=await original(query,cases,trace)
        for c in out:c.rerank_score=.35
        out[-1].rerank_score=.29;out[-2].rerank_score=.3
        return out
    engine.models.rerank=rerank
    response=await engine.build(sample_request())
    assert response.status=='READY'
    scores=[x['rerank_score'] for x in response.diagnostics['candidate_cases']]
    assert .3 in scores and .35 in scores and .29 not in scores
    assert response.diagnostics['above_min_score_count']==response.diagnostics['recalled_count']-1


@pytest.mark.asyncio
async def test_evidence_service_timeout_is_not_reported_as_no_usable_cases(tmp_path):
    from case_experience.demo import sample_request
    engine=regression_engine(tmp_path);original=engine.models.call
    async def call(stage,payload,schema,trace,**kwargs):
        if stage=='evidence':
            assert len(payload['cases'])==1
            raise httpx.ReadTimeout('test')
        return await original(stage,payload,schema,trace,**kwargs)
    engine.models.call=call
    response=await engine.build(sample_request())
    assert response.status=='TIMEOUT'
    assert response.diagnostics['comparable_count']>=3
    assert response.diagnostics['evidence_case_count']==0
    assert response.case_experience_bundle is None


@pytest.mark.asyncio
async def test_one_invalid_case_does_not_discard_other_valid_cases(tmp_path):
    from case_experience.demo import sample_request
    engine=regression_engine(tmp_path);original=engine.models.call;bad=[]
    async def call(stage,payload,schema,trace,**kwargs):
        result=await original(stage,payload,schema,trace,**kwargs)
        if stage=='evidence':
            if not bad:bad.append(payload['cases'][0]['case_id'])
            if result.cases[0].case_id in bad:result.cases[0].future_trajectory[0].source_refs=['INVALID_SOURCE']
        return result
    engine.models.call=call
    response=await engine.build(sample_request())
    assert response.status=='READY' and response.diagnostics['evidence_case_count']>=3
    assert not set(bad)&set(response.provenance['case_ids'])


def test_saved_result_endpoint_respects_mode_and_patient(tmp_path):
    from fastapi.testclient import TestClient
    from case_experience.app import create_app
    from case_experience.demo import sample_request
    s=Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs',timeout_ms=10000)
    with TestClient(create_app(s)) as client:
        req=sample_request().model_dump(mode='json');req['use_case']=True
        result=client.post('/case-experience/v1/answer',json=req).json()
        assert result['status']=='READY' and result['experience']['status']=='READY'
        saved=client.get('/case-experience/v1/results/latest-successful',params={'patient_id':req['query_patient_id']})
        assert saved.status_code==200 and saved.json()['result']['trace_id']==result['trace_id']
        assert client.get('/case-experience/v1/results/latest-successful',params={'patient_id':'OTHER'}).status_code==404


@pytest.mark.asyncio
async def test_slow_case_is_cancelled_after_enough_valid_evidence(tmp_path):
    from case_experience.demo import sample_request
    import asyncio
    engine=regression_engine(tmp_path,evidence_grace_seconds=0);original=engine.models.call;slow=[];cancelled=[]
    async def call(stage,payload,schema,trace,**kwargs):
        if stage=='evidence':
            if not slow:slow.append(payload['cases'][0]['case_id'])
            if payload['cases'][0]['case_id'] in slow:
                try:await asyncio.sleep(60)
                finally:cancelled.append(True)
        return await original(stage,payload,schema,trace,**kwargs)
    engine.models.call=call
    result=await asyncio.wait_for(engine.build(sample_request()),2)
    assert result.status=='READY' and cancelled
    assert result.diagnostics['evidence_unfinished_count']==1
    assert not set(slow)&set(result.provenance['case_ids'])
    import json
    rows=json.loads((engine.s.runs_dir/result.trace_id/'evidence_unfinished_cases.json').read_text())
    assert rows[0]['reason_code']=='EVIDENCE_GRACE_EXPIRED'
    assert rows[0]['validated_case_count_at_stop']>=3


@pytest.mark.asyncio
async def test_build_timeout_does_not_claim_enough_valid_evidence(tmp_path):
    import asyncio
    import json
    from case_experience.demo import sample_request
    engine=regression_engine(tmp_path)
    original=engine.models.call
    started=asyncio.Event()

    async def call(stage,payload,schema,trace,**kwargs):
        if stage=='evidence':
            started.set()
            await asyncio.Event().wait()
        return await original(stage,payload,schema,trace,**kwargs)

    engine.models.call=call
    request=sample_request().model_copy(update={'timeout_ms':250})
    result=await asyncio.wait_for(engine.build(request),2)
    assert started.is_set() and result.status=='TIMEOUT'
    rows=json.loads((engine.s.runs_dir/result.trace_id/'evidence_unfinished_cases.json').read_text())
    assert len(rows)==result.diagnostics['evidence_unfinished_count']>0
    assert all(row['reason_code']=='BUILD_INTERRUPTED' for row in rows)
    assert all(row['validated_case_count_at_stop']==0 and '已获得' not in row['reason'] for row in rows)


def test_original_notes_keep_exact_offsets_even_for_repeated_action_quotes():
    text = ('病程记录-2026/01/01 09:00:00日常病程记录:   。'
            '已予抗感染治疗；已予抗感染治疗，继续机械通气。  ')
    timeline,_ = parse_rows('P',[{'id':7,'operation_record':text}])
    for event in timeline.events:
        for ref in event.source_refs:
            assert ref.source_start is not None and ref.source_end is not None
            assert text[ref.source_start:ref.source_end] == ref.quote
            assert ref.record_id == '7'
    repeated = [event.source_refs[0] for event in timeline.events
                if event.kind == 'treatment' and event.text == '已予抗感染治疗']
    assert len(repeated) == 2
    assert repeated[0].source_start != repeated[1].source_start
    assert all(event.time_basis == 'document_timestamp' for event in timeline.events)
