import asyncio
import json
from datetime import timedelta
from pathlib import Path
import httpx
import pytest
from fastapi.testclient import TestClient
from case_experience.config import Settings
from case_experience.demo import demo_timelines, sample_request, DemoModels, ANCHOR
from case_experience.index import SliceIndex
from case_experience.engine import Engine, validate_slice, validate_bundle, bounded_events
from case_experience.models import AnswerRequest, Event, Timeline, Plan, SliceBatch, Bundle
from case_experience.temporal import make_past, split, decision_windows, BoundaryError
from case_experience.adapters import LocalTimelineClient, MatcherClient
from case_experience.app import create_app
from case_experience.client import ExperienceClient, answer_with_optional_experience
from case_experience.provider import Models


@pytest.fixture
def settings(tmp_path):
    return Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs',timeout_ms=10000)


@pytest.fixture
def engine(settings):
    index=SliceIndex(settings.data_dir/'demo-index.sqlite3')
    for timeline in demo_timelines(24):index.ingest(timeline)
    return Engine(settings,index,LocalTimelineClient(index),DemoModels())


def trace_file(settings,response,name):
    return json.loads((settings.runs_dir/response.trace_id/(name+'.json')).read_text())


def test_available_time_prevents_backdated_leak():
    timeline=next(demo_timelines(1))
    timeline.events[1].occurred_at=ANCHOR-timedelta(hours=1)
    past,future=split(timeline,ANCHOR)
    assert [e.event_id for e in past]==['SYN_000_past']
    assert [e.event_id for e in future]==['SYN_000_future']


def test_bounded_past_keeps_late_source_evidence_without_future():
    timeline=next(demo_timelines(1))
    event=timeline.events[0].model_copy(deep=True)
    event.text='背景信息'*300+'正在机械通气，并实际使用升压药'
    event.source_refs[0].quote=event.text
    past=make_past(timeline,ANCHOR)
    result=bounded_events([event],ANCHOR,past=True)
    assert result[0]['text']==event.text
    assert result[0]['source_refs'][0]['quote']==event.text
    assert result[0]['excerpt_truncated'] is False
    assert all(x['relative_hours']<=0 for x in bounded_events(past.past_state,ANCHOR,past=True))


def test_comparison_topics_recover_same_day_source_without_pulling_future_or_late_records():
    template=next(demo_timelines(1)).events[0]
    anchor=ANCHOR.replace(hour=16)

    def event(identifier, offset, text, known_offset=None):
        timestamp=anchor+timedelta(hours=offset)
        available=timestamp if known_offset is None else anchor+timedelta(hours=known_offset)
        source=template.source_refs[0].model_copy(update={'source_id':identifier, 'quote':text})
        return template.model_copy(update={'event_id':identifier, 'occurred_at':timestamp,
            'available_at':available, 'text':text, 'source_refs':[source]})

    events=[event('background',-48,'既往记录'),event('older_match',-30,'机械通气'),
            event('same_day',-6,'未进行机械通气'),event('nearer',-4,'观察记录'),
            event('late',-3,'机械通气',1),event('latest',-2,'近期记录'),event('future',1,'机械通气')]
    baseline={row['event_id'] for row in bounded_events(events,anchor,past=True)}
    assert 'same_day' not in baseline
    focused={row['event_id']:row for row in bounded_events(events,anchor,past=True,focus=['机械通气'])}
    assert baseline < focused.keys()
    assert focused['same_day']['source_refs'][0]['quote']=='未进行机械通气'
    assert not {'older_match','late','future'} & focused.keys()


def test_reject_missing_timezone_and_available_time():
    raw=next(demo_timelines(1)).model_dump(mode='json')
    raw['events'][0].pop('available_at')
    with pytest.raises(ValueError):Timeline.model_validate(raw)
    raw=sample_request().model_dump(mode='json');raw['query_anchor_time']='2026-01-01T08:00:00'
    with pytest.raises(ValueError):AnswerRequest.model_validate(raw)


def test_reject_summary_index(engine):
    timeline=next(demo_timelines(1));timeline.provenance_kind='retrospective_summary'
    with pytest.raises(BoundaryError):engine.index.ingest(timeline)


def test_one_anchor_per_patient_and_current_exclusion(engine):
    timeline=list(demo_timelines(2))[1];timeline.case_id='OTHER_ENCOUNTER';timeline.patient_id='SYN_PATIENT_000'
    engine.index.ingest(timeline)
    cases=engine.index.search('乳酸持续偏高 尿量减少','SYN_PATIENT_001','synthetic')
    assert len({c.patient_id for c in cases})==len(cases)<=20
    assert 'SYN_PATIENT_001' not in {c.patient_id for c in cases}
    assert all(e.available_at<=c.anchor_time and e.occurred_at<=c.anchor_time for c in cases for e in c.past_state)
    assert engine.index.search('乳酸','x','clinical')==[]


@pytest.mark.asyncio
async def test_ready_and_complete_trace(engine,settings):
    req=sample_request();response=await engine.build(req)
    assert response.status=='READY',trace_file(settings,response,'failure') if (settings.runs_dir/response.trace_id/'failure.json').exists() else response
    assert len(response.provenance['case_ids'])>=3
    assert response.case_experience_bundle.contrastive_patterns
    for filename in ['00_question','01_case_plan','02_top20_cases','03_reranked_cases','04_applicability','05_case_evidence','06_decision_points','07_decision_episodes','08_case_experience_bundle','09_fixed_knowledge','10_final_input','11_draft_answer','12_guard','13_final_answer']:
        assert (settings.runs_dir/response.trace_id/(filename+'.json')).exists()
    for file in (settings.runs_dir/response.trace_id).glob('demo_applicability*.json'):
        payload=json.loads(file.read_text())['input']
        text=json.dumps(payload)
        assert 'future_events' not in text
        assert '指标下降' not in text and '指标继续升高' not in text
    assert trace_file(settings,response,'03_reranked_cases')[0]['original_rank'] is not None


@pytest.mark.asyncio
async def test_not_needed_does_not_retrieve(engine):
    def forbidden(*args,**kwargs):raise AssertionError('should not search')
    engine.index.search=forbidden
    assert (await engine.build(sample_request('总结今日病情'))).status=='NOT_NEEDED'


@pytest.mark.asyncio
async def test_treatment_episodes_include_nonintervention_and_censor(engine,settings):
    response=await engine.build(sample_request('如何回顾治疗方案？'))
    assert response.status=='READY'
    episodes=trace_file(settings,response,'07_decision_episodes')
    priority_ids=[case['case_id'] for case in trace_file(settings,response,'02b_priority_cases')]
    unique_matrix_ids={episode['case_id'] for episode in episodes}
    assert len(priority_ids)==len(set(priority_ids))==20
    assert len(episodes)==len(unique_matrix_ids)==20
    assert unique_matrix_ids==set(priority_ids)
    evidence_candidate_ids=priority_ids[:12]
    assert len(evidence_candidate_ids)==12
    assert response.provenance['case_ids']==evidence_candidate_ids
    none=[ep for ep in episodes if ep['action_category']=='DEFER_OR_NONE']
    assert none and all(ep['state_6h']['missing'] for ep in none)
    treated=[ep for ep in episodes if ep['action_event_ref']]
    assert treated and all(ep['state_48h']['censored'] for ep in treated)
    assert all(ep['window_basis']=='documented_action_time' for ep in treated)


def test_windows_do_not_invent_exact_measurement():
    timeline=list(demo_timelines(2))[1]
    windows=decision_windows(timeline,ANCHOR+timedelta(hours=2))
    assert windows['state_6h']['missing']
    assert windows['state_24h']['offset_from_target_hours']==2
    assert windows['state_72h']['censored']


@pytest.mark.asyncio
async def test_insufficient_usable_never_extracts(engine):
    original=engine.models.call
    async def check(stage,payload,schema,trace,**kwargs):
        if stage=='evidence':raise AssertionError('must exit before evidence')
        result=await original(stage,payload,schema,trace,**kwargs)
        if stage=='applicability':
            for item in result.cases:
                for comparison in item.topic_comparisons:comparison.relation='UNKNOWN'
        return result
    engine.models.call=check
    assert (await engine.build(sample_request())).status=='NO_USABLE_CASE'


@pytest.mark.asyncio
async def test_stale_original_rejected(engine):
    original=engine.raw.get
    async def changed(case_id):
        timeline=await original(case_id);timeline.events[0].text='回填修改'
        return timeline
    engine.raw.get=changed
    assert (await engine.build(sample_request())).status=='NO_USABLE_CASE'


@pytest.mark.asyncio
async def test_cross_case_source_refs_rejected(engine):
    original=engine.models.call
    async def corrupt(stage,payload,schema,trace,**kwargs):
        result=await original(stage,payload,schema,trace,**kwargs)
        if stage=='evidence':
            for c in result.cases:
                for claim in c.future_trajectory:claim.source_refs=['another_patient_source']
        return result
    engine.models.call=corrupt
    response=await engine.build(sample_request())
    assert response.status=='FAILED' and response.case_experience_bundle is None


@pytest.mark.asyncio
@pytest.mark.parametrize('unauthorized_after_correction', [False, True])
async def test_evidence_schema_failure_gets_one_correction(engine, unauthorized_after_correction):
    original = engine.models.call
    attempts = {}

    async def overflow_once(stage, payload, schema, trace, **kwargs):
        result = await original(stage, payload, schema, trace, **kwargs)
        if stage != 'evidence':
            return result
        key = tuple(case['case_id'] for case in payload['cases'])
        if key not in attempts:
            attempts[key] = 1
            bad = result.model_dump(mode='json')
            bad['cases'][0]['future_trajectory'][0]['source_refs'] = ['ref'] * 21
            return schema.model_validate(bad)
        assert attempts[key] == 1
        assert payload['validation_feedback'][0]['type'] == 'too_long'
        assert 'input' not in payload['validation_feedback'][0]
        assert set(payload['allowed_topics_by_field']) == set(key)
        assert all(fields['outcome_reference'] == []
                   for fields in payload['allowed_topics_by_field'].values())
        attempts[key] += 1
        if unauthorized_after_correction:
            for case in result.cases:
                case.outcome_reference = case.future_trajectory[:1]
        return result

    engine.models.call = overflow_once
    response = await engine.build(sample_request())
    assert response.status == ('FAILED' if unauthorized_after_correction else 'READY')
    if unauthorized_after_correction:
        assert response.case_experience_bundle is None
        assert trace_file(engine.s, response, '05_case_evidence') == []
    assert attempts and set(attempts.values()) == {2}


@pytest.mark.asyncio
async def test_future_horizon_and_no_outcomes_in_input(engine):
    original=engine.models.call;observed=[]
    async def inspect(stage,payload,schema,trace,**kwargs):
        if stage=='evidence':
            observed.extend(payload['cases'])
            assert all(e['kind'] not in ('outcome','treatment') for c in payload['cases'] for e in c['future_events'])
        result=await original(stage,payload,schema,trace,**kwargs)
        if stage=='planner':result.time_horizons=[6]
        return result
    engine.models.call=inspect
    response=await engine.build(sample_request())
    assert response.status=='NO_USABLE_CASE'
    assert response.diagnostics['with_followup_count']==0 and not observed


@pytest.mark.asyncio
async def test_budget_cancels_and_returns_timeout(engine):
    cancelled=[]
    async def slow(*args,**kwargs):
        try:await asyncio.sleep(10)
        finally:cancelled.append(True)
    engine.models.call=slow
    req=sample_request();req.timeout_ms=10
    response=await engine.build(req)
    assert response.status=='TIMEOUT' and cancelled
    assert not response.case_useful and response.case_experience_bundle is None


@pytest.mark.asyncio
async def test_duplicate_request_id_creates_separate_trace(engine):
    req=sample_request('总结病情')
    a,b=await asyncio.gather(engine.build(req),engine.build(req))
    assert a.trace_id!=b.trace_id and a.request_id==b.request_id


@pytest.mark.asyncio
async def test_batches_concurrent_and_max_four(engine):
    active=0;peak=0;original=engine.models.call
    async def record(stage,payload,schema,trace,**kwargs):
        nonlocal active,peak
        if stage=='applicability':
            assert len(payload['cases'])<=4
            active+=1;peak=max(peak,active)
            await asyncio.sleep(.03)
            active-=1
        return await original(stage,payload,schema,trace,**kwargs)
    engine.models.call=record
    assert (await engine.build(sample_request())).status=='READY'
    assert peak>=2


@pytest.mark.asyncio
async def test_guard_only_one_correction(engine):
    original=engine.models.call;reason_calls=0
    async def fail_guard(stage,payload,schema,trace,**kwargs):
        nonlocal reason_calls
        result=await original(stage,payload,schema,trace,**kwargs)
        if stage=='guard':result.patient_fact_unsupported=True
        if stage=='reasoner':reason_calls+=1
        return result
    engine.models.call=fail_guard
    req=AnswerRequest(**sample_request('总结病情').model_dump(),use_case=False)
    response=await engine.answer(req)
    assert response['status']=='UNVERIFIED' and response['answer'] is None
    assert response['corrected'] and reason_calls==2


@pytest.mark.asyncio
async def test_not_needed_final_input_omits_case(engine,settings):
    req=AnswerRequest(**sample_request('总结病情').model_dump())
    response=await engine.answer(req)
    assert response['status']=='READY'
    payload=json.loads((settings.runs_dir/response['trace_id']/'10_final_input.json').read_text())
    assert 'CASE_EXPERIENCE' not in payload


@pytest.mark.asyncio
async def test_live_missing_models_fails_without_demo(settings):
    live=settings.model_copy(update={'mode':'live'})
    app=create_app(live)
    async with app.router.lifespan_context(app):
        result=await app.state.engine.build(sample_request())
    assert result.status=='FAILED' and result.mode=='live'


def test_http_validation_security(settings):
    app=create_app(settings)
    with TestClient(app) as c:
        assert c.get('/').status_code==200
        assert c.get('/case-experience/v1/status').status_code==200
        assert c.get('/case-experience/v1/patients').json()['patient_ids']
        req=sample_request().model_dump(mode='json');req['request_id']='../../secret'
        assert c.post('/case-experience/v1/build',json=req).status_code==422
        assert c.post('/case-experience/v1/build',json={},headers={'Origin':'https://example.com'}).status_code==403
        assert c.post('/case-experience/v1/build',content='x'*131073).status_code==413
        r=c.post('/case-experience/v1/build',json=sample_request().model_dump(mode='json'))
        assert r.json()['status']=='READY'
        assert c.get('/case-experience/v1/metrics').json()['requests']==1


@pytest.mark.asyncio
async def test_sdk_degrades_on_error_and_parallel_baseline():
    async def handler(request):return httpx.Response(503)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        sdk=ExperienceClient('http://experience',client=http)
        captured={}
        async def knowledge():return ['existing knowledge']
        async def reason(payload):captured.update(payload);return 'baseline answer'
        assert await answer_with_optional_experience(sample_request(),knowledge,reason,sdk)=='baseline answer'
        assert 'CASE_EXPERIENCE' not in captured and captured['FIXED_KNOWLEDGE']==['existing knowledge']


@pytest.mark.asyncio
async def test_sdk_rejects_demo_by_default(engine):
    response=await engine.build(sample_request())
    req=sample_request();req.request_id=response.request_id
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json=response.model_dump(mode='json')))) as http:
        assert await ExperienceClient('http://experience',client=http).build(req) is None
        assert await ExperienceClient('http://experience',client=http,allow_demo=True).build(req)


@pytest.mark.asyncio
async def test_matcher_uses_external_query_and_polls_shared_job(settings):
    calls=[]
    async def handler(req):
        calls.append(req)
        return httpx.Response(202,json={'job_id':'shared-job'}) if req.method=='POST' else httpx.Response(200,json={
            'status':'completed','payload':{'api_version':'experience-recall-v1','candidates':[]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        matcher=MatcherClient(settings,http)
        result=await matcher.recall({'documents':[{'text':'known state'}]})
        assert result['job_id']=='shared-job'
        assert [r.url.path for r in calls]==['/api/experience-recall','/api/jobs/shared-job']


@pytest.mark.asyncio
async def test_provider_validates_rerank_indices(settings,engine):
    cases=engine.index.search('乳酸','x','synthetic')[:3]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'results':[{'index':0,'relevance_score':1}]*3}))) as http:
        models=Models(settings.model_copy(update={'rerank_base':'http://model'}),http)
        with pytest.raises(ServiceError):await models.rerank('test',cases,engine.trace(sample_request()))


@pytest.mark.asyncio
async def test_provider_model_payload_and_logs(settings,engine):
    seen=[]
    async def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200,json={'model':'actual-revision','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'need_case_experience':False,'task_description':'summary','case_goals':[],'time_horizons':[],'focus':[],'case_utility_query':''})}}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        models=Models(settings.model_copy(update={'llm_base':'http://model','llm_key':'secret-test'}),http)
        trace=engine.trace(sample_request())
        result=await models.call('planner',{'question':'summary'},Plan,trace)
        assert not result.need_case_experience
        assert seen[0]['do_sample'] is False and seen[0]['enable_thinking'] is False and seen[0]['temperature']==0
        assert 'secret-test' not in ''.join(p.read_text() for p in trace.path.glob('*.json'))


from case_experience.adapters import ServiceError


@pytest.mark.asyncio
async def test_aggregate_cross_case_binding_fails(engine):
    original=engine.models.call
    async def bad(stage,payload,schema,trace,**kwargs):
        result=await original(stage,payload,schema,trace,**kwargs)
        if stage=='aggregate':result.trajectory_branches[0].case_ids=['unrelated_case']
        return result
    engine.models.call=bad
    response=await engine.build(sample_request())
    assert response.status=='FAILED' and response.case_experience_bundle is None


@pytest.mark.asyncio
async def test_contrast_cannot_cite_future_as_pre_anchor(engine):
    original=engine.models.call
    async def bad(stage,payload,schema,trace,**kwargs):
        result=await original(stage,payload,schema,trace,**kwargs)
        if stage=='aggregate':result.contrastive_patterns[0].pre_anchor_event_refs=['SYN_000/SYN_000_future']
        return result
    engine.models.call=bad
    assert (await engine.build(sample_request())).status=='FAILED'


@pytest.mark.asyncio
async def test_failed_experience_still_calls_baseline_answer(engine):
    original=engine.models.call;inputs=[]
    async def failed(stage,payload,schema,trace,**kwargs):
        if stage=='planner':raise RuntimeError('upstream unavailable')
        if stage=='reasoner':inputs.append(payload)
        return await original(stage,payload,schema,trace,**kwargs)
    engine.models.call=failed
    result=await engine.answer(AnswerRequest(**sample_request().model_dump()))
    assert result['experience']['status']=='FAILED' and result['status']=='READY'
    assert 'CASE_EXPERIENCE' not in inputs[0]


@pytest.mark.asyncio
async def test_correction_can_pass(engine):
    original=engine.models.call;guards=0
    async def once(stage,payload,schema,trace,**kwargs):
        nonlocal guards
        result=await original(stage,payload,schema,trace,**kwargs)
        if stage=='guard':
            guards+=1
            result.case_causality_overreach=guards==1
        return result
    engine.models.call=once
    result=await engine.answer(AnswerRequest(**sample_request('总结病情').model_dump(),use_case=False))
    assert result['status']=='READY' and result['corrected'] and guards==2


@pytest.mark.asyncio
@pytest.mark.parametrize('add_citation', [True, False])
async def test_case_answer_requires_citation_for_named_historical_case(engine, add_citation):
    from case_experience.models import AnswerDraft

    original = engine.models.call
    drafts = []

    async def model(stage, payload, schema, trace, **kwargs):
        if stage != 'reasoner':
            return await original(stage, payload, schema, trace, **kwargs)
        if 'CASE_EXPERIENCE' not in payload:
            return AnswerDraft(answer=f"历史病例 {drafts[0]['CASE_EXPERIENCE']['case_evidence_units'][0]['case_id']}。")
        unit = payload['CASE_EXPERIENCE']['case_evidence_units'][0]
        drafts.append(payload)
        if len(drafts) == 2:
            assert payload['GUARD_ERRORS']['case_ids_missing_evidence_unit_citations'] == [unit['case_id']]
            if add_citation:
                return AnswerDraft(answer=f"历史病例 {unit['case_id']}（证据 `{unit['id']}`）。")
        return AnswerDraft(answer=f"历史病例 {unit['case_id']}（无证据编号）。")

    engine.models.call = model
    result = await engine.answer(AnswerRequest(**sample_request().model_dump()))
    assert result['experience']['status'] == 'READY'
    assert result['corrected'] and len(drafts) == 2
    assert result['status'] == ('READY' if add_citation else 'UNVERIFIED')
    assert bool(result['answer']) == add_citation


@pytest.mark.asyncio
async def test_missing_episode_rejects_treatment_bundle(engine):
    original=engine.models.call
    async def bad(stage,payload,schema,trace,**kwargs):
        result=await original(stage,payload,schema,trace,**kwargs)
        if stage=='episodes':result.episodes.pop()
        return result
    engine.models.call=bad
    assert (await engine.build(sample_request('治疗方案复盘'))).status=='FAILED'


@pytest.mark.asyncio
async def test_model_identity_metadata_and_input_budget(settings,engine):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:pytest.fail('should not call provider'))) as http:
        models=Models(settings.model_copy(update={'llm_base':'http://model','max_input_chars':1000}),http)
        with pytest.raises(ServiceError):await models.call('planner',{'text':'x'*1001},Plan,engine.trace(sample_request()))


@pytest.mark.asyncio
async def test_raw_api_binds_identity(settings):
    from case_experience.adapters import RawTimelineClient
    timeline=next(demo_timelines(1))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json=timeline.model_dump(mode='json')))) as http:
        raw=RawTimelineClient(settings.model_copy(update={'raw_api_url':'http://raw'}),http)
        with pytest.raises(BoundaryError):await raw.get('someone_else')


@pytest.mark.asyncio
async def test_offline_ablations_isolate_wrong_future(engine,settings):
    from case_experience.evaluation import research_arms,synthetic_questions,QUESTION_CLASSES
    req=sample_request();response=await engine.build(req)
    arms,mapping=research_arms(req,response,settings.runs_dir/response.trace_id)
    assert 'CASE_EXPERIENCE' not in arms['A']
    assert 'case_evidence_units' in arms['C']['CASE_EXPERIENCE']
    assert all('future' not in c for c in arms['D']['CASE_EXPERIENCE']['past_only_cases'])
    assert mapping and all(k!=v for k,v in mapping.items())
    assert len(synthetic_questions())==100 and len(QUESTION_CLASSES)==20
    assert json.loads((settings.runs_dir/response.trace_id/'response.json').read_text())['status']=='READY'


def test_local_service_disallows_nonlocal_binding():
    with pytest.raises(ValueError):Settings(host='0.0.0.0')


@pytest.mark.asyncio
async def test_sdk_timeout_is_bounded():
    async def slow(request):await asyncio.sleep(1);return httpx.Response(200,json={})
    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as http:
        assert await ExperienceClient('http://service',client=http).build(sample_request(),timeout_ms=5) is None


@pytest.mark.asyncio
async def test_bundle_size_cannot_expand_final_prompt(engine):
    engine.s=engine.s.model_copy(update={'max_bundle_chars':1000})
    response=await engine.build(sample_request())
    assert response.status=='NO_USABLE_CASE' and response.case_experience_bundle is None


@pytest.mark.asyncio
async def test_prepared_plan_reused_and_bound_to_patient(engine,settings):
    req=sample_request('治疗方案复盘')
    original=engine.models.call;planners=0;knowledge=[]
    async def capture(stage,payload,schema,trace,**kwargs):
        nonlocal planners
        if stage=='planner':planners+=1
        if stage=='decision_points':knowledge.extend(payload['FIXED_KNOWLEDGE'])
        return await original(stage,payload,schema,trace,**kwargs)
    engine.models.call=capture
    planned=await engine.prepare(req)
    assert planned.status=='PLANNED'
    changed=req.model_copy(update={'query_patient_id':'different','plan_token':planned.plan_token})
    assert (await engine.build(changed)).status=='FAILED'
    req.plan_token=planned.plan_token;req.fixed_knowledge=['实际检索返回的固定知识']
    response=await engine.build(req)
    assert response.status=='READY' and response.trace_id==planned.trace_id
    assert planners==1 and knowledge==['实际检索返回的固定知识']
    assert trace_file(settings,response,'09_fixed_knowledge')==req.fixed_knowledge
    assert (await engine.build(req)).status=='FAILED'  # One use only.


@pytest.mark.asyncio
async def test_sdk_parallel_planning_waits_for_fixed_knowledge(settings):
    import time
    app=create_app(settings)
    original=app.state.engine.models.call;phases=[]
    knowledge_started=asyncio.Event();planner_started=asyncio.Event()
    async def model(stage,payload,schema,trace,**kwargs):
        if stage=='planner':
            planner_started.set()
            await asyncio.wait_for(knowledge_started.wait(),1)
        if stage=='decision_points':
            phases.append(payload['FIXED_KNOWLEDGE'])
        return await original(stage,payload,schema,trace,**kwargs)
    app.state.engine.models.call=model
    async def knowledge():
        knowledge_started.set()
        await asyncio.wait_for(planner_started.wait(),1)
        return ['parallel retrieval knowledge']
    async def final(payload):
        assert payload['FIXED_KNOWLEDGE']==['parallel retrieval knowledge']
        assert 'CASE_EXPERIENCE' in payload
        return 'done'
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
            sdk=ExperienceClient('http://test',client=http,allow_demo=True)
            result=await answer_with_optional_experience(sample_request('治疗方案复盘'),knowledge,final,sdk)
    assert result=='done' and phases==[['parallel retrieval knowledge']]


@pytest.mark.asyncio
async def test_prepared_expiry_degrades(engine):
    req=sample_request();plan=await engine.prepare(req)
    engine.prepared[plan.plan_token]['expires']=0
    req.plan_token=plan.plan_token
    assert (await engine.build(req)).status=='FAILED'
    assert not engine.prepared


@pytest.mark.asyncio
async def test_noncase_offline_naive_arm_still_retrieves(engine,settings):
    from case_experience.evaluation import retrieve_controls,research_arms
    req=sample_request('总结今日病情');response=await engine.build(req)
    assert response.status=='NOT_NEEDED'
    controls=await retrieve_controls(engine,req,engine.trace(req))
    arms,mapping=research_arms(req,response,settings.runs_dir/response.trace_id,control_records=controls)
    assert 'CASE_EXPERIENCE' not in arms['A'] and 'CASE_EXPERIENCE' not in arms['C']
    assert arms['B']['CASE_EXPERIENCE']['historical_case_summaries']
    assert arms['D']['CASE_EXPERIENCE']['past_only_cases']
    assert mapping and all(k!=v for k,v in mapping.items())


@pytest.mark.asyncio
async def test_twenty_decisions_cover_comparable_cases_without_followup(engine, settings):
    original_call = engine.models.call
    original_get = engine.raw.get
    no_followup = 'SYN_000'
    compared = set()
    sent_pairs = set()

    async def get_timeline(case_id):
        timeline = await original_get(case_id)
        if case_id == no_followup:
            return timeline.model_copy(update={'events':[
                event for event in timeline.events if event.occurred_at <= ANCHOR]})
        return timeline

    async def model(stage, payload, schema, trace, **kwargs):
        if stage == 'decision_points':
            return schema.model_validate({'points':[
                {'id': f'D{i:02}', 'question': f'合成决策点 {i}'} for i in range(20)]})
        if stage == 'episodes':
            case_ids = {case['case_id'] for case in payload['cases']}
            point_ids = {point['id'] for point in payload['decision_points']['points']}
            pairs = {(case_id, point_id) for case_id in case_ids for point_id in point_ids}
            assert len(pairs) <= 12
            assert sent_pairs.isdisjoint(pairs)
            sent_pairs.update(pairs)
            compared.update(case_ids)
        return await original_call(stage, payload, schema, trace, **kwargs)

    engine.raw.get = get_timeline
    engine.models.call = model
    response = await engine.build(sample_request('如何回顾治疗方案？'))
    episodes = trace_file(settings, response, '07_decision_episodes')
    eligible = {row['case_id'] for row in trace_file(settings, response, '04_applicability')
                if row['usable'] and not row['fatal_mismatch']}
    expected = {(case_id, f'D{i:02}') for case_id in eligible for i in range(20)}
    assert compared == eligible and len(eligible) >= 3 and no_followup in eligible
    assert {(episode['case_id'], episode['decision_point_id']) for episode in episodes} == expected == sent_pairs
    assert len(episodes) == len(expected)
    missing = [episode for episode in episodes if episode['case_id'] == no_followup]
    assert len(missing) == 20 and all(episode['state_6h']['missing'] for episode in missing)
    assert no_followup not in response.provenance.get('case_ids', [])


@pytest.mark.asyncio
@pytest.mark.parametrize(('note','status','expected'),[
    (None, None, 'NO_ACTION_RECORDED'),
    ('未实施抗感染治疗', 'NOT_PERFORMED', 'NOT_PERFORMED'),
    ('计划暂缓抗感染治疗', 'PLANNED', 'PLANNED'),
    ('暂缓抗感染治疗', 'PLANNED', 'DOCUMENTED_DEFERRED'),
])
async def test_episode_distinguishes_missing_action_from_documented_deferral(
        engine, settings, note, status, expected):
    original_get = engine.raw.get
    original_call = engine.models.call
    sample_case = 'SYN_000'

    async def get_timeline(case_id):
        timeline = await original_get(case_id)
        if case_id == sample_case and note:
            event = timeline.events[1].model_copy(deep=True)
            event.event_id = 'SYN_NON_ACTION'
            event.text = note
            event.action_status = status
            event.source_refs[0].source_id = 'SYN_NON_ACTION_SRC'
            event.source_refs[0].quote = note
            timeline.events.append(event)
        return timeline

    async def model(stage, payload, schema, trace, **kwargs):
        if stage == 'evidence':
            payload = {**payload, 'cases':[
                {**case, 'future_events':[event for event in case['future_events']
                                          if event['event_id'] != 'SYN_NON_ACTION']}
                for case in payload['cases']]}
        result = await original_call(stage, payload, schema, trace, **kwargs)
        if stage == 'episodes':
            for episode in result.episodes:
                if episode.case_id == sample_case:
                    episode.action = '模型声称明确决定暂缓'
                    if note:
                        episode.non_action_event_ref = 'SYN_NON_ACTION'
                        episode.source_refs = ['SYN_NON_ACTION_SRC']
        return result

    engine.raw.get = get_timeline
    engine.models.call = model
    response = await engine.build(sample_request('如何回顾治疗方案？'))
    assert response.status == 'READY'
    episode = next(item for item in trace_file(settings,response,'07_decision_episodes')
                   if item['case_id'] == sample_case)
    assert episode['record_status'] == expected
    assert episode['action'] == (note or '未见行动记录，不能证明未实施或明确暂缓。')
    assert episode['decision_time'] is None and episode['state_6h']['missing']


@pytest.mark.asyncio
@pytest.mark.parametrize('second_valid', [False, True])
async def test_applicability_schema_failure_retries_once_without_changing_sources(
        engine, settings, second_valid):
    original_call = engine.models.call
    calls = {}
    original_inputs = {}

    async def model(stage, payload, schema, trace, **kwargs):
        if stage == 'applicability':
            key = tuple(case['case_id'] for case in payload['cases'])
            calls[key] = calls.get(key, 0) + 1
            sources = {field: payload[field] for field in
                       ('CURRENT_PATIENT', 'cases', 'comparison_topics', 'plan')}
            if calls[key] == 1:
                original_inputs[key] = json.dumps(sources, sort_keys=True)
            else:
                assert json.dumps(sources, sort_keys=True) == original_inputs[key]
                assert payload['validation_feedback'][0]['type'] == 'json_invalid'
                assert 'input' not in payload['validation_feedback'][0]
            if calls[key] == 1 or not second_valid:
                return schema.model_validate_json('{"cases":')
        return await original_call(stage, payload, schema, trace, **kwargs)

    engine.models.call = model
    response = await engine.build(sample_request())
    assert calls and set(calls.values()) == {2}
    assert response.status == ('READY' if second_valid else 'FAILED')
    directory = settings.runs_dir / response.trace_id
    records = list(directory.glob('applicability_validation_*.json'))
    assert len(records) == len(calls)
    assert all(len(json.loads(path.read_text())) == (1 if second_valid else 2)
               for path in records)
    if not second_valid:
        assert not response.case_useful
        assert trace_file(settings, response, '04_applicability') == []


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_correction', [False, True])
async def test_applicability_reference_repair_does_not_replace_valid_judgment(
        engine, settings, invalid_correction):
    original_call = engine.models.call
    repairs = []
    target = 'SYN_000'

    async def model(stage, payload, schema, trace, **kwargs):
        output = await original_call(stage,payload,schema,trace,**kwargs)
        if stage != 'applicability':
            return output
        if 'correction_topics_by_case' in payload:
            repairs.append(payload)
            assert payload['correction_topics_by_case'] == {target:['尿量减少']}
            assert len(payload['cases']) == 1
            assert 'future_events' not in payload['cases'][0]
            if invalid_correction:
                output.cases[0].topic_comparisons[0].topic = '乳酸持续偏高'
                output.cases[0].topic_comparisons[0].relation = 'MISMATCH'
        else:
            for case in output.cases:
                if case.case_id == target:
                    from case_experience.applicability import SourceTopicSelection
                    case.topic_comparisons.append(SourceTopicSelection(
                        topic='尿量减少',relation='MATCH',
                        current_observation_ref='INVALID_CURRENT_REF',past_observation_ref='H000'))
        return output

    engine.models.call = model
    response = await engine.build(sample_request())
    assert response.status == 'READY'
    assert len(repairs) == 1
    outcome = next(row for row in trace_file(settings,response,'04_applicability')
                   if row['case_id'] == target)
    relations = {row['topic']:row['relation'] for row in outcome['topic_comparisons']}
    assert relations['乳酸持续偏高'] == 'MATCH'
    assert relations['尿量减少'] == ('UNKNOWN' if invalid_correction else 'MATCH')
    assert len(outcome['source_validation_errors']) == int(invalid_correction)


@pytest.mark.asyncio
async def test_build_api_displays_all_ten_treatment_decisions(settings):
    app = create_app(settings)
    service = app.state.engine
    original_search = service.index.search
    original_get = service.raw.get
    retained_actions = set()

    def search(*args, **kwargs):
        cases = original_search(*args, **kwargs)[:10]
        retained_actions.update([
            case.case_id for case in cases if any(
                event.kind == 'treatment' for event in service.index.timeline(case.case_id).events)
        ][:3])
        return cases

    async def get_timeline(case_id):
        timeline = await original_get(case_id)
        if case_id not in retained_actions:
            return timeline.model_copy(update={'events':[
                event for event in timeline.events if event.kind != 'treatment']})
        return timeline

    service.index.search = search
    service.raw.get = get_timeline
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        response = await client.post('/case-experience/v1/build',
                                     json=sample_request('如何回顾治疗方案？').model_dump(mode='json'))
    assert response.status_code == 200
    result = response.json()
    assert result['status'] == 'READY'
    assert len(result['decision_points']) == 1
    episodes = result['decision_episodes']
    assert len(episodes) == len({item['case_id'] for item in episodes}) == 10
    recorded = [row for row in episodes if row['record_status'] == 'DOCUMENTED_ACTION']
    missing = [row for row in episodes if row['record_status'] == 'NO_ACTION_RECORDED']
    assert len(recorded) == 3 and len(missing) == 7
    assert {row['case_id'] for row in recorded} == retained_actions
    assert all(row['action'] in [ref['quote'] for ref in row['source_refs']] for row in recorded)
    assert all(row['documented_reason'] == '' and row['decision_time'] is None and
               all(window['missing'] for window in row['hour_windows'].values()) for row in missing)
    assert all('未见行动记录' in row['action'] for row in missing)


def test_hour_windows_require_precise_original_observations_and_bind_cointerventions():
    from case_experience.models import SourceRef

    def event(identifier, hours, *, kind='observation', status='UNKNOWN',
              time_basis=None, verification='original_record'):
        when = ANCHOR + timedelta(hours=hours)
        return Event(event_id=identifier, occurred_at=when, available_at=when, kind=kind,
            text='合成时间边界测试记录', action_status=status,
            treatment_ref=identifier if kind=='treatment' else None,
            source_refs=[SourceRef(source_id=identifier,version='test',record_id=identifier,
                field='record',quote='合成时间边界测试记录',verification_status=verification)],
            **({'time_basis':time_basis} if time_basis is not None else {}))

    precise = 'source_timestamp'
    action = event('index_action',0,kind='treatment',status='EXECUTED',time_basis=precise)
    timeline = Timeline(case_id='TEST',patient_id='TEST',dataset='clinical',
        provenance_kind='original_timestamped',complete_through=ANCHOR+timedelta(hours=80),
        event_complete_through=ANCHOR+timedelta(hours=25),events=[
            action,
            event('observed',2,time_basis=precise),
            event('document_clock',3),
            event('unverified_quote',4,time_basis=precise,verification='unverified'),
            event('plan_only',5,time_basis=precise,status='PLANNED'),
            event('simultaneous',0,kind='treatment',status='EXECUTED',time_basis=precise),
            event('unknown_time',4,kind='treatment',status='CONTINUED'),
            event('later',10,kind='treatment',status='STOPPED',time_basis=precise),
        ])
    windows = decision_windows(timeline,action.occurred_at,action.event_id)
    first = windows['state_6h']
    assert first['event_ref'] == 'observed'
    assert first['observation_source_refs'][0]['source_id'] == 'observed'
    assert [item['event_ref'] for item in first['co_interventions']] == ['simultaneous']
    assert [item['event_ref'] for item in windows['state_24h']['co_interventions']] == ['simultaneous','later']
    assert not windows['state_24h']['censored'] and windows['state_48h']['censored']
    without_precise_observations = timeline.model_copy(update={'events':[
        value for value in timeline.events if value.event_id != 'observed']})
    assert all(window['missing'] for window in
               decision_windows(without_precise_observations,action.occurred_at,action.event_id).values())


@pytest.mark.asyncio
async def test_single_grounded_case_can_build(settings):
    index=SliceIndex(settings.data_dir/'singleton.sqlite3')
    index.ingest(next(demo_timelines(1)))
    single=Engine(settings,index,LocalTimelineClient(index),DemoModels())
    response=await single.build(sample_request())
    assert response.status=='READY'
    assert {unit['case_id'] for unit in response.case_experience_bundle.case_evidence_units}=={'SYN_000'}
    assert any('个案观察' in line for line in response.case_experience_bundle.limitations)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['repaired', 'fallback', 'rejected'])
async def test_retrospective_answer_checks_cited_original_before_release(engine, monkeypatch, outcome):
    from case_experience.models import AnswerDraft, Guard, OriginalFactCheck

    request = AnswerRequest(**sample_request().model_dump())
    result = await engine.build(sample_request())
    assert result.status == 'READY'
    unit = result.case_experience_bundle.case_evidence_units[0]
    keys = {(unit['case_id'], event['occurred_at'][:10]) for event in unit['events']}
    supported = f"历史病例 {unit['id']} 的合成指标为 6.0 mg/L。"
    unsupported = f"另一晚升至 7 mg/L（{unit['id']}）"
    draft = supported + unsupported
    fallback = '依据当前资料继续观察。' if outcome == 'fallback' else '另一个历史患者指标升至 7。'

    async def originals(requested):
        assert requested == keys
        return {key: [{'text': '合成指标为 6 mg/L。'}] for key in keys}

    async def build(*args, **kwargs):
        return result

    original = engine.models.call
    checked = []

    async def model(stage, payload, schema, trace, **kwargs):
        if stage == 'reasoner':
            if 'GUARD_ERRORS' in payload:
                assert payload['GUARD_ERRORS']['originally_unsupported_case_claims'] == [unsupported]
                assert 'originally_unsupported_case_evidence' not in payload['GUARD_ERRORS']
                return AnswerDraft(answer=supported if outcome == 'repaired' else draft)
            return AnswerDraft(answer=draft if 'CASE_EXPERIENCE' in payload else fallback)
        if stage == 'original_fact_guard':
            checked.append(payload['DRAFT'])
            assert len(payload['ORIGINAL_FIELDS']) == len(keys)
            assert [item['id'] for item in payload['CITED_UNITS']] == [unit['id']]
            assert all(item['records'][0]['text'] == '合成指标为 6 mg/L。'
                       for item in payload['ORIGINAL_FIELDS'])
            # The model misses a fabricated value in one branch. The literal guard still rejects it.
            if outcome == 'fallback':
                return OriginalFactCheck(unsupported=False)
            return OriginalFactCheck(unsupported=payload['DRAFT'] == draft,
                unsupported_claims=[unsupported] if payload['DRAFT'] == draft else [])
        if stage == 'guard' and payload.get('DRAFT') == fallback:
            assert 'CASE_EXPERIENCE' not in payload
            return Guard(patient_fact_unsupported=False,case_fact_unsupported=outcome == 'rejected',
                case_causality_overreach=False,case_probability_overreach=False,case_overrides_fixed_knowledge=False)
        return await original(stage, payload, schema, trace, **kwargs)

    monkeypatch.setattr(Engine, 'retrospective', property(lambda self: True))
    monkeypatch.setattr(engine, 'source_request', lambda req: req)
    monkeypatch.setattr(engine, 'build', build)
    monkeypatch.setattr(engine.raw, 'get_original_fields', originals, raising=False)
    monkeypatch.setattr(engine.models, 'call', model)
    response = await engine.answer(request)
    assert checked == ([draft, supported] if outcome == 'repaired' else [draft, draft])
    assert response['corrected']
    assert response['status'] == ('UNVERIFIED' if outcome == 'rejected' else 'READY')
    assert response['answer'] == {'repaired': supported, 'fallback': fallback, 'rejected': None}[outcome]
    assert response['case_experience_used'] == (outcome == 'repaired')


@pytest.mark.asyncio
@pytest.mark.parametrize('recall_timeout_ms,expected', [(500, 'NO_USABLE_CASE'), (20, 'TIMEOUT')])
async def test_recall_budget_is_separate_from_build_request(engine, recall_timeout_ms, expected):
    from types import SimpleNamespace

    cancelled = []

    async def recall(*args):
        try:
            await asyncio.sleep(0.12)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return []

    engine.retriever = SimpleNamespace(search=recall)
    engine.s = engine.s.model_copy(update={'recall_timeout_ms': recall_timeout_ms})
    request = sample_request().model_copy(update={'timeout_ms': 75})
    response = await engine.build(request)
    assert response.status == expected
    assert bool(cancelled) == (expected == 'TIMEOUT')
    if cancelled:
        assert trace_file(engine.s, response, 'failure')['code'] == 'RECALL_TIMEOUT'
    else:
        assert response.timings_ms['recall'] >= 100


@pytest.mark.asyncio
async def test_oversized_patient_originals_split_by_citation(engine, monkeypatch):
    from case_experience.models import OriginalFactCheck

    units = [
        {'id': 'E1', 'case_id': 'SYN', 'anchor_time': '2026-01-01',
         'events': [{'occurred_at': '2026-01-02'}]},
        {'id': 'E2', 'case_id': 'SYN', 'anchor_time': '2026-01-01',
         'events': [{'occurred_at': '2026-01-03'}]},
    ]
    engine.s = engine.s.model_copy(update={'max_input_chars': 1700})
    monkeypatch.setattr(Engine, 'retrospective', property(lambda self: True))

    async def originals(keys):
        return {key: [{'text': 'X' * 900}] for key in keys}

    calls = {}

    async def model(stage, payload, schema, trace):
        ids = tuple(payload['CHECK_ONLY_EVIDENCE_IDS'])
        calls[ids] = payload
        return OriginalFactCheck(unsupported=not ids, unsupported_claims=['另有历史断言'] if not ids else [])

    monkeypatch.setattr(engine.raw, 'get_original_fields', originals, raising=False)
    monkeypatch.setattr(engine.models, 'call', model)
    trace = engine.trace(sample_request())
    issues = await engine.check_original_case_facts(
        '病例内容（E1）。另一证据（E2）。另有历史断言。', {'case_evidence_units': units}, trace)
    assert issues == {'claims': ['另有历史断言']}
    assert set(calls) == {(), ('E1',), ('E2',)}
    assert calls[()]['ALL_CITED_EVIDENCE_IDS'] == ['E1', 'E2']
    assert all(len(calls[ids]['ORIGINAL_FIELDS']) == 1 for ids in [('E1',), ('E2',)])


def test_literal_observation_requires_original_record_and_explicit_date():
    from case_experience.engine import literal_original_observation

    unit = {'id': 'E1', 'case_id': 'SYN', 'text': '合成病历观察。',
            'events': [{'occurred_at': '2026-01-02T08:00:00+08:00',
                        'source_refs': [{'quote':'合成病历观察。','verification_status':'summary_only'}]}]}
    bundle = {'case_evidence_units': [unit]}
    assert literal_original_observation(bundle) is None
    unit['events'][0]['source_refs'][0]['verification_status'] = 'original_record'
    assert '2026-01-02 的病历原文（E1）：「合成病历观察。」' in literal_original_observation(bundle)
    unit['text'] = '合成病历推断。'
    assert literal_original_observation(bundle) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('reject_original', [False, True])
@pytest.mark.parametrize('starts_with_case', [False, True])
async def test_fallback_original_quote_is_checked_before_release(engine, settings, monkeypatch,
                                                                reject_original, starts_with_case):
    from case_experience.models import AnswerDraft, OriginalFactCheck

    result = await engine.build(sample_request())
    unit = result.case_experience_bundle.case_evidence_units[0]
    unit['text'] = '合成病历观察。'
    unit['events'][0]['source_refs'][0].update(
        quote=unit['text'], verification_status='original_record')
    real_build = engine.build
    verified = []

    async def build(req, trace=None):
        # The real build must approve the case and topic in this answer's own
        # trace. A stubbed bundle has no comparability record, so the append
        # never runs and the guard branches below would go untested.
        built = await real_build(req, trace)
        for candidate in built.case_experience_bundle.case_evidence_units:
            if candidate['id'] == unit['id']:
                candidate.update(text=unit['text'], events=unit['events'])
        verified.append((unit['case_id'], unit['comparison_topic'])
                        in trace.verified_case_topics)
        return built

    async def originals(keys):
        return {key: [{'text': unit['text']}] for key in keys}

    original_call = engine.models.call

    async def model(stage, payload, schema, trace, **kwargs):
        if stage == 'reasoner':
            return AnswerDraft(answer='普通回答。' if not starts_with_case or 'CASE_EXPERIENCE' not in payload
                               else f"历史病例 {unit['case_id']}。")
        if stage == 'original_fact_guard':
            cited = bool(payload['CITED_UNITS'])
            return OriginalFactCheck(unsupported=cited and reject_original)
        return await original_call(stage, payload, schema, trace, **kwargs)

    monkeypatch.setattr(Engine, 'retrospective', property(lambda self: True))
    monkeypatch.setattr(engine, 'source_request', lambda req: req)
    monkeypatch.setattr(engine, 'build', build)
    monkeypatch.setattr(engine.raw, 'get_original_fields', originals, raising=False)
    monkeypatch.setattr(engine.models, 'call', model)
    response = await engine.answer(AnswerRequest(**sample_request().model_dump()))

    def saved(name):
        path = settings.runs_dir/response['trace_id']/(name+'.json')
        return json.loads(path.read_text()) if path.exists() else None

    assert verified == [True]
    # Both branches reach the two checks: the appended quote exists, the
    # ordinary guard and the original-record guard both see that final draft.
    assert saved('literal_original_skipped') is None
    assert unit['text'] in saved('11_literal_original_draft')['answer']
    assert saved('12_literal_original_guard') is not None
    assert response['status'] == 'READY'
    assert response['case_experience_used'] is not reject_original
    assert (unit['text'] in response['answer']) is not reject_original
    rejected = saved('literal_original_fact_rejections')
    if reject_original:
        # Comparability passed but the original-record guard rejected the quote,
        # so the already verified ordinary answer is released instead.
        assert rejected['evidence_ids'] == [unit['id']]
        assert response['answer'] == '普通回答。'
    else:
        assert not rejected
        # The released draft names the case, the original day and the evidence
        # unit, and the final bundle keeps the comparability-verified units.
        assert (f"历史病例 {unit['case_id']} 在 2026-01-02 的病历原文"
                f"（{unit['id']}）：「{unit['text']}」") in response['answer']
        assert any(item['id'] == unit['id'] for item in response['answer_case_evidence_units'])


@pytest.mark.asyncio
async def test_bind_literal_original_preserves_same_case_date_and_verbatim_source(engine, monkeypatch):
    text = '影像提示右肺出现局灶性病变，报告已复核。'
    unit = {'id':'E1','case_id':'SYN','text':'影像提示右肺出现局灶性病变',
            'events':[{'event_id':'event-1','occurred_at':'2026-01-02T10:00:00+08:00'}]}

    async def originals(keys):
        assert keys == {('SYN','2026-01-02')}
        return {('SYN','2026-01-02'):[{'text':text,'record_id':1,'field':'examine','sha256':'proof'}]}

    monkeypatch.setattr(engine.raw,'get_original_fields',originals,raising=False)
    bundle = await engine.bind_literal_original(
        {'case_evidence_units':[unit]},engine.trace(sample_request()))
    bound = bundle['case_evidence_units'][0]
    assert bound['text'] == text
    assert bound['events'][0]['text'] == text
    assert bound['events'][0]['source_refs'][0]['quote'] == text
    assert bound['events'][0]['occurred_at'] == unit['events'][0]['occurred_at']
    assert 'source_refs' not in unit['events'][0]


def test_compact_episode_case_keeps_nonidentical_quotes():
    from case_experience.engine import compact_episode_case

    event = {'text':'same', 'source_refs':[{'source_id':'1','quote':'same'},
                                          {'source_id':'2','quote':'additional'}]}
    original = {'past_state':[], 'future_events':[event]}
    case = compact_episode_case(original)
    assert case['future_events'][0]['source_refs'] == [
        {'source_id':'1','quote_is_event_text':True}, {'source_id':'2','quote':'additional'}]
    assert original['future_events'][0]['source_refs'][0]['quote'] == 'same'


@pytest.mark.asyncio
async def test_literal_append_requires_verified_case_and_topic(engine, monkeypatch):
    import asyncio
    from case_experience.models import AnswerDraft, Guard

    monkeypatch.setattr(type(engine), 'retrospective', property(lambda self: True))
    trace = engine.trace(sample_request())
    original = '已经核对的原文观察。'
    unit = {'id': 'E1', 'case_id': 'SYN', 'comparison_topic': 'observed-state',
            'text': original, 'events': [{'occurred_at': '2026-01-02',
                'source_refs': [{'quote': original, 'verification_status': 'original_record'}]}]}
    bundle = {'case_evidence_units': [unit]}
    calls = []
    passing = {'value': True}

    async def guard(stage, payload, schema, trace):
        calls.append((stage, payload['DRAFT']))
        errors = dict.fromkeys(Guard.model_fields, False)
        return Guard.model_validate({**errors, 'case_fact_unsupported': not passing['value']})

    async def check(*args):
        return {}

    monkeypatch.setattr(engine.models, 'call', guard)
    monkeypatch.setattr(engine, 'check_original_case_facts', check)
    async with asyncio.timeout(20) as deadline:
        trace.verified_case_topics = {('SYN', 'other-topic'), ('OTHER', 'observed-state')}
        assert await engine.try_literal_original(AnswerDraft(answer='基本回答'), bundle, {}, trace, deadline) is None
        assert not calls
        trace.verified_case_topics.add(('SYN', 'observed-state'))
        result = await engine.try_literal_original(AnswerDraft(answer='基本回答'), bundle, {}, trace, deadline)
        assert result is not None and original in result[0].answer
        # The ordinary guard reviews the same final draft; when it rejects, the
        # already verified ordinary answer is released instead of the append.
        passing['value'] = False
        assert await engine.try_literal_original(AnswerDraft(answer='基本回答'), bundle, {}, trace, deadline) is None
    assert calls == [('guard', result[0].answer)]*2
