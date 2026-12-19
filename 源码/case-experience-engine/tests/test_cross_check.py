import asyncio
import json
import pytest
from fastapi.testclient import TestClient
from case_experience.config import Settings
from case_experience.app import create_app
from case_experience.demo import sample_request, demo_timelines, DemoModels
from case_experience.index import SliceIndex
from case_experience.engine import Engine
from case_experience.adapters import LocalTimelineClient
from case_experience.cross_check import CrossCheckRequest, cross_check


@pytest.fixture
def engine(tmp_path):
    s=Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs',evidence_batch_size=4)
    index=SliceIndex(s.data_dir/'index.sqlite3')
    for timeline in demo_timelines(20):index.ingest(timeline)
    return Engine(s,index,LocalTimelineClient(index),DemoModels())


def request(question=None):
    return CrossCheckRequest(**(sample_request(question) if question else sample_request()).model_dump())


@pytest.mark.asyncio
async def test_routes_are_independent_and_reviewer_runs_after_both(engine):
    original=engine.models.call;calls=[]
    async def record(stage,payload,schema,trace,**kwargs):
        if stage=='reasoner':
            assert 'DIRECT_ANSWER' not in payload and 'ENHANCED_ANSWER' not in payload
            assert 'SOURCE_EVIDENCE' not in payload
            calls.append(('reasoner',payload))
        if stage=='crosscheck':
            assert len([x for x in calls if x[0]=='reasoner'])==2
            calls.append((stage,payload))
        return await original(stage,payload,schema,trace,**kwargs)
    engine.models.call=record
    req=request();result=await cross_check(engine,req)
    assert result['status']=='READY',result['reason']
    answers=[p for stage,p in calls if stage=='reasoner']
    assert sum('CASE_EXPERIENCE' in p for p in answers)==1
    assert answers[0]['CURRENT_PATIENT']==answers[1]['CURRENT_PATIENT']
    assert answers[0]['FIXED_KNOWLEDGE']==answers[1]['FIXED_KNOWLEDGE']
    assert result['direct']['trace_id']!=result['enhanced']['trace_id']
    assert result['requires_clinical_review'] is True
    assert result['comparison']['findings'][0]['source_refs'][0] in result['evidence_catalog']
    log=engine.s.runs_dir/result['trace_id']
    assert json.loads((log/'cross_check_response.json').read_text())['status']=='READY'
    assert (log/'route_requests.json').exists()


@pytest.mark.asyncio
async def test_routes_start_concurrently(engine):
    started={key:asyncio.Event() for key in (True,False)}
    original=engine.answer
    async def answer(req):
        started[req.use_case].set()
        await asyncio.wait_for(started[not req.use_case].wait(),1)
        return await original(req)
    engine.answer=answer
    assert (await cross_check(engine,request()))['status']=='READY'


@pytest.mark.asyncio
async def test_noncase_does_not_claim_comparison(engine):
    original=engine.models.call
    async def guarded(stage,*args,**kwargs):
        assert stage!='crosscheck'
        return await original(stage,*args,**kwargs)
    engine.models.call=guarded
    result=await cross_check(engine,request('总结今日病情'))
    assert result['status']=='SKIPPED' and result['comparison'] is None
    assert result['direct']['status']=='READY'
    assert result['enhanced']['experience']['status']=='NOT_NEEDED'


@pytest.mark.asyncio
async def test_ordinary_fallback_is_not_compared_as_enhanced(engine):
    original=engine.answer

    async def answer(req):
        result=await original(req)
        if req.use_case:
            result.update(answer='普通回答。',case_experience_used=False)
        return result

    engine.answer=answer
    result=await cross_check(engine,request())
    assert result['status']=='SKIPPED'
    assert result['enhanced']['experience']['status']=='READY'
    assert result['comparison'] is None


@pytest.mark.asyncio
async def test_unverified_route_is_not_compared_or_released(engine):
    original=engine.answer
    async def answer(req):
        if not req.use_case:return {'status':'UNVERIFIED','answer':None}
        return await original(req)
    engine.answer=answer
    result=await cross_check(engine,request())
    assert result['status']=='PARTIAL' and result['comparison'] is None
    assert result['direct']['answer'] is None and result['enhanced']['status']=='READY'


@pytest.mark.asyncio
async def test_branch_exception_preserves_other_branch(engine):
    original=engine.answer
    async def answer(req):
        if req.use_case:raise RuntimeError('dependency failure')
        return await original(req)
    engine.answer=answer
    result=await cross_check(engine,request())
    assert result['status']=='PARTIAL' and result['direct']['status']=='READY'
    assert result['enhanced']['status']=='FAILED'


@pytest.mark.asyncio
@pytest.mark.parametrize('fault',['fake_source','case_gold_standard','fake_quote'])
async def test_untrusted_review_is_withheld(engine,fault):
    original=engine.models.call
    async def corrupt(stage,payload,schema,trace,**kwargs):
        out=await original(stage,payload,schema,trace,**kwargs)
        if stage=='crosscheck':
            if fault=='fake_source':out.findings[0].source_refs=['CASE:imaginary']
            elif fault=='case_gold_standard':out.findings[0].assessment='consistent'
            else:out.findings[0].direct_claim='未经该路线说出的结论'
        return out
    engine.models.call=corrupt
    result=await cross_check(engine,request())
    assert result['status']=='PARTIAL' and result['comparison'] is None
    assert result['direct']['status']==result['enhanced']['status']=='READY'


@pytest.mark.asyncio
async def test_comparison_timeout_preserves_answers(engine):
    original=engine.models.call
    async def timeout(stage,*args,**kwargs):
        if stage=='crosscheck':raise TimeoutError()
        return await original(stage,*args,**kwargs)
    engine.models.call=timeout
    result=await cross_check(engine,request())
    assert result['status']=='TIMEOUT' and result['comparison'] is None
    assert result['direct']['answer'] and result['enhanced']['answer']


@pytest.mark.asyncio
async def test_overall_deadline_cancels_both_routes(engine):
    engine.s=engine.s.model_copy(update={'timeout_ms':1,'max_timeout_ms':1,'recall_timeout_ms':1,'answer_timeout_ms':1})
    cancelled=[]
    async def slow(req):
        try:await asyncio.sleep(10)
        finally:cancelled.append(req.use_case)
    engine.answer=slow
    result=await cross_check(engine,request())
    assert result['status']=='TIMEOUT' and sorted(cancelled)==[False,True]


def test_entry_and_api_are_opt_in_without_service_token(tmp_path):
    s=Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs')
    app=create_app(s);calls=[];original=app.state.engine.models.call
    async def record(stage,*args,**kwargs):
        calls.append(stage);return await original(stage,*args,**kwargs)
    app.state.engine.models.call=record
    with TestClient(app) as client:
        home=client.get('/');assert 'id="cross-check-entry"' in home.text
        page=client.get('/cross-check');assert 'data-workspace="cross-check"' in page.text
        assert 'id="token"' not in home.text and 'id="token"' not in page.text
        assert not calls
        payload=request().model_dump(mode='json')
        # Existing endpoints never request the new comparison stage.
        assert client.post('/case-experience/v1/answer',json={**payload,'use_case':True}).json()['status']=='READY'
        assert 'crosscheck' not in calls
        result=client.post('/case-experience/v1/cross-check',json=payload)
        assert result.status_code==200 and result.json()['status']=='READY'
        assert calls.count('crosscheck')==1
        payload['plan_token']='a'*32
        assert client.post('/case-experience/v1/cross-check',json=payload).status_code==422
