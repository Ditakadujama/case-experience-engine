import json
from datetime import datetime, date
import httpx
import pytest
from case_experience.config import Settings
from case_experience.models import Timeline, AnswerRequest
from case_experience.summary_source import parse_summary, SummarySource, LIMITATIONS, ZONE
from case_experience.summary_index import SummaryIndex, create_index
from case_experience.temporal import split, snapshot_hash, BoundaryError
from case_experience.engine import Engine, current_input
from case_experience.demo import DemoModels, sample_request
from case_experience.adapters import LocalTimelineClient
from case_experience.app import create_app


def record(patient='TEST_PATIENT',id=1):
    return dict(id=id,patient_id=patient,summary_through_date=date(2026,1,2),
        generated_at=None,created_at=datetime(2026,2,1),updated_at=datetime(2026,2,2),
        transfer_before_or_reason='没有日期的背景',transfer_exam_results='没有日期的检查',
        post_transfer_condition='无日期内容不能用作某天状态\n2026-01-01：乳酸持续偏高，尿量减少，给予抗感染治疗。计划调整呼吸机治疗。\n2026-01-02：指标下降，状态趋稳。\n病情发展趋势：全程结局不能作为前一日已知信息\n2026-01-03：超出截止日期的内容')


def settings(tmp_path):
    return Settings(mode='live',source_kind='icu_summary',source_db_host='localhost',source_db_name='test_db',
        source_db_user='test',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs',timeout_ms=10000,evidence_grace_seconds=0)


def test_parser_provenance_dates_exact_quotes_and_recorded_actions():
    row=record();t=parse_summary(row)
    assert t.provenance_kind=='retrospective_summary'
    assert t.event_complete_through.date()==date(2026,1,2)
    assert {e.occurred_at.date() for e in t.events}=={date(2026,1,1),date(2026,1,2)}
    assert all(e.time_basis=='summary_event_date' and e.available_at.date()==date(2026,2,2) for e in t.events)
    assert all(r.quote in row['post_transfer_condition'] for e in t.events for r in e.source_refs)
    assert len([e for e in t.events if e.kind=='treatment'])==1
    assert all('全程结局' not in e.text and '无日期内容' not in e.text and '超出截止' not in e.text for e in t.events)


def test_strict_boundary_rejects_summary_and_retrospective_is_explicit():
    t=parse_summary(record());a=t.events[0].occurred_at
    with pytest.raises(BoundaryError):split(t,a)
    past,future=split(t,a,allow_retrospective=True)
    assert all(e.occurred_at<=a and e.available_at>a for e in past)
    assert all(e.occurred_at>a for e in future)
    with pytest.raises(BoundaryError):split(t,datetime(2026,1,3,tzinfo=ZONE),allow_retrospective=True)
    raw=t.model_dump();raw['provenance_kind']='original_timestamped'
    with pytest.raises(ValueError):Timeline.model_validate(raw)
    assert snapshot_hash(past)!=snapshot_hash(split(parse_summary(record()|{'updated_at':datetime(2026,2,3)}),a,True)[0])


@pytest.mark.parametrize('update',[{'summary_through_date':None},{'created_at':None,'updated_at':None},{'post_transfer_condition':'没有日期的摘要'}])
def test_missing_summary_metadata_is_not_fabricated(update):
    with pytest.raises(BoundaryError):parse_summary(record()|update)


def test_compact_fts_recall_reconstructs_only_past_and_excludes_patient(tmp_path):
    i=SummaryIndex(tmp_path/'summary.sqlite3')
    for n in range(24):i.ingest(parse_summary(record('TEST_'+str(n),n)))
    cases=i.search('乳酸持续偏高 尿量减少','TEST_0','clinical')
    assert len(cases)==20 and len({c.patient_id for c in cases})==20
    assert all(c.patient_id!='TEST_0' for c in cases)
    assert all(e.occurred_at<=c.anchor_time for c in cases for e in c.past_state)
    assert i.search('乳酸','x','synthetic')==[]
    with i.connect() as c:
        rows=c.execute('SELECT payload FROM slices').fetchall()
        assert all('past_state' not in r[0] and len(r[0])<200 for r in rows)
        assert c.execute('SELECT COUNT(*) FROM timelines').fetchone()[0]==24
    assert create_index(settings(tmp_path)).path.name=='icu-summary-index.sqlite3'
    assert create_index(settings(tmp_path).model_copy(update={'mode':'demo'})).path.name=='demo-index.sqlite3'


def test_index_source_binding(tmp_path):
    path=tmp_path/'bound.sqlite3';SummaryIndex(path,'first')
    with pytest.raises(BoundaryError):SummaryIndex(path,'second')


def test_source_uses_read_only_transactions_and_cleanup(tmp_path,monkeypatch):
    commands=[]
    class Cursor:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def execute(self,sql,args=()):commands.append((sql,args))
        def fetchall(self):return [{'ok':1}]
    class Connection:
        def cursor(self):return Cursor()
        def rollback(self):commands.append(('ROLLBACK',()))
        def close(self):commands.append(('CLOSE',()))
    monkeypatch.setattr('case_experience.summary_source.pymysql.connect',lambda **kw:Connection())
    source=SummarySource(settings(tmp_path))
    assert source.read('SELECT 1 WHERE %s',('test',))==[{'ok':1}]
    assert [s for s,_ in commands]==['START TRANSACTION READ ONLY','SELECT 1 WHERE %s','ROLLBACK','CLOSE']
    with pytest.raises(ValueError):SummarySource(settings(tmp_path).model_copy(update={'source_table':'bad; DROP TABLE x'}))


@pytest.mark.asyncio
async def test_context_uses_selected_event_date_not_snapshot_date(tmp_path):
    source=SummarySource(settings(tmp_path))
    async def get(case):return parse_summary(record(case))
    source.get=get
    ctx=await source.context('TEST_PATIENT','2026-01-01T00:00:00+08:00')
    assert ctx['analysis_scope']=='retrospective_summary'
    assert '指标下降' not in json.dumps(ctx,ensure_ascii=False)
    assert '后续信息' in ctx['current_patient_key_context']['patient_summary']
    latest=await source.context('TEST_PATIENT')
    assert latest['query_anchor_time']=='2026-01-02T00:00:00+08:00'
    with pytest.raises(BoundaryError):await source.context('TEST_PATIENT','2026-01-03T00:00:00+08:00')


@pytest.mark.asyncio
async def test_context_reports_clipped_observations_and_treatments_without_changing_source(tmp_path):
    from case_experience.models import BuildRequest
    source=SummarySource(settings(tmp_path))
    timeline=parse_summary(record())
    observation=next(e for e in timeline.events if e.kind=='observation')
    treatment=next(e for e in timeline.events if e.kind=='treatment')
    timeline.events=[observation.model_copy(update={'text':'长病程内容'*2000})]+[
        treatment.model_copy(update={'event_id':f'T{i}','text':'长治疗内容'*200,'action_status':'EXECUTED'})
        for i in range(22)]
    original=timeline.model_dump_json()
    async def get(case):return timeline
    source.get=get
    ctx=await source.context('TEST_PATIENT','2026-01-01T00:00:00+08:00')
    current=ctx['current_patient_key_context']
    assert '原文字符未展示' in current['patient_summary'] and '原文字符未展示' in current['recent_course']
    assert '2条未展示，20条正文被截短' in current['patient_summary']
    assert len(current['current_treatments'])==20
    assert all(item.endswith('【本条治疗原文已截短】') for item in current['current_treatments'])
    assert timeline.model_dump_json()==original
    req=BuildRequest.model_validate(ctx)
    assert '载入不完整' in current_input(req)['CURRENT_PATIENT']['patient_summary']


@pytest.mark.asyncio
async def test_short_context_does_not_claim_truncation(tmp_path):
    source=SummarySource(settings(tmp_path))
    async def get(case):return parse_summary(record(case))
    source.get=get
    ctx=await source.context('TEST_PATIENT','2026-01-01T00:00:00+08:00')
    assert '载入不完整' not in json.dumps(ctx,ensure_ascii=False)
    assert '已截短' not in json.dumps(ctx,ensure_ascii=False)


@pytest.mark.asyncio
async def test_recent_course_selects_recorded_dates_instead_of_three_fragments(tmp_path):
    source=SummarySource(settings(tmp_path))
    timeline=parse_summary(record())
    base=next(e for e in timeline.events if e.kind=='observation')
    timeline.event_complete_through=datetime(2026,1,10,tzinfo=ZONE)
    timeline.events=[base.model_copy(update={'event_id':f'D{day}_{i}',
        'occurred_at':datetime(2026,1,day,tzinfo=ZONE),'text':f'第{day}日原文片段{i}'})
        for day in (1,3,7,10) for i in range(5)]
    original=timeline.model_dump_json()
    async def get(case):return timeline
    source.get=get
    ctx=await source.context('TEST_PATIENT','2026-01-07T00:00:00+08:00')
    course=ctx['current_patient_key_context']['recent_course']
    assert all(f'第{day}日原文片段{i}' in course for day in (1,3,7) for i in range(5))
    assert '第10日' not in course
    assert '非连续72小时' in course
    assert timeline.model_dump_json()==original


@pytest.mark.asyncio
async def test_recent_course_keeps_previous_three_fragments_when_adding_long_earlier_day(tmp_path):
    from case_experience.models import BuildRequest
    source=SummarySource(settings(tmp_path))
    timeline=parse_summary(record())
    base=next(e for e in timeline.events if e.kind=='observation')
    timeline.events=[base.model_copy(update={'event_id':'EARLIER','text':'早日长原文'*2000})]+[
        base.model_copy(update={'event_id':f'LATEST{i}','occurred_at':datetime(2026,1,2,tzinfo=ZONE),
                               'text':f'保留近期片段{i}'*100}) for i in range(3)]
    async def get(case):return timeline
    source.get=get
    ctx=await source.context('TEST_PATIENT','2026-01-02T00:00:00+08:00')
    course=ctx['current_patient_key_context']['recent_course']
    assert all(event.text in course for event in timeline.events[-3:])
    assert '原文字符未展示' in course
    assert course.index('[EARLIER ')<course.index('[LATEST0 ')
    BuildRequest.model_validate(ctx)


@pytest.mark.asyncio
async def test_retrospective_full_pipeline_forces_scope_and_propagates_limitations(tmp_path):
    s=settings(tmp_path);index=create_index(s)
    for n in range(24):
        row=record('TEST_'+str(n),n)
        row['post_transfer_condition']=row['post_transfer_condition'].replace('指标下降，状态趋稳。','指标下降，状态趋稳，继续呼吸机治疗。')
        index.ingest(parse_summary(row))
    raw=LocalTimelineClient(index)

    async def original_fields(keys):
        return {key:[{'text':'指标下降，状态趋稳，继续呼吸机治疗。'}] for key in keys}

    raw.get_original_fields=original_fields
    engine=Engine(s,index,raw,DemoModels())
    req=AnswerRequest(**sample_request('乳酸持续偏高，治疗后有哪些病程变化？').model_dump(),use_case=True)
    result=await engine.answer(req)
    assert result['status']=='READY'
    assert result['experience']['status']=='READY',result['experience']['reason']
    assert result['analysis_scope']=='retrospective_summary'
    assert result['experience']['case_experience_bundle']['limitations']==LIMITATIONS
    folder=s.runs_dir/result['trace_id']
    assert json.loads((folder/'00_question.json').read_text())['analysis_scope']=='retrospective_summary'
    assert json.loads((folder/'10_final_input.json').read_text())['SOURCE_LIMITATIONS']==LIMITATIONS
    episodes=json.loads((folder/'07_decision_episodes.json').read_text())
    assert episodes and any(e['action_event_ref'] for e in episodes)
    assert all(e['decision_time'] is None and e['window_basis'] is None for e in episodes)
    assert all(e['state_6h']['missing'] for e in episodes)
    direct=await engine.answer(req.model_copy(update={'use_case':False,'request_id':'DIRECT_TEST'}))
    assert direct['status']=='READY' and direct['analysis_scope']=='retrospective_summary'
    data=json.loads((s.runs_dir/direct['trace_id']/'10_final_input.json').read_text())
    assert data['SOURCE_LIMITATIONS']==LIMITATIONS and 'CASE_EXPERIENCE' not in data


def test_health_and_source_profiles_do_not_expose_credentials(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    s=settings(tmp_path).model_copy(update={'source_db_password':'DO_NOT_EXPOSE'})
    monkeypatch.setattr(SummarySource,'profile',lambda self:{'source':'test_db.icu_disease_summary','patients_total':24})
    with TestClient(create_app(s,models=DemoModels())) as client:
        health=client.get('/healthz').json()
        assert health['analysis_scope']=='retrospective_summary'
        assert health['source_name']=='test_db.icu_disease_summary'
        profile=client.get('/case-experience/v1/source/profile').json()
        assert profile['patients_total']==24
        assert 'DO_NOT_EXPOSE' not in json.dumps(client.get('/case-experience/v1/status').json())


@pytest.mark.asyncio
async def test_large_evidence_is_bounded_without_truncating_source_references(tmp_path):
    s=settings(tmp_path).model_copy(update={'max_bundle_chars':10000});index=create_index(s)
    for n in range(24):
        row=record('BUDGET_'+str(n),n)
        row['post_transfer_condition']=row['post_transfer_condition'].replace('指标下降，状态趋稳。','指标下降，状态趋稳。'*60)
        index.ingest(parse_summary(row))
    engine=Engine(s,index,LocalTimelineClient(index),DemoModels())
    response=await engine.build(sample_request())
    assert response.status=='READY',response.reason
    assert 3<=response.diagnostics['aggregated_case_count']<response.diagnostics['evidence_case_count']
    assert len(response.case_experience_bundle.model_dump_json())<=s.max_bundle_chars
    for unit in response.case_experience_bundle.case_evidence_units:
        for event in unit['events']:
            assert event['time_basis']=='summary_event_date' and event['date_precision']=='day'
            for ref in event['source_refs']:
                assert len(ref['version'])==64 and ref['field']=='post_transfer_condition'
                original=next(r for e in index.timeline(unit['case_id']).events for r in e.source_refs if r.source_id==ref['source_id'])
                assert ref['quote']==original.quote
    small=Engine(s.model_copy(update={'max_bundle_chars':1000}),index,LocalTimelineClient(index),DemoModels())
    response=await small.build(sample_request().model_copy(update={'request_id':'SMALL_BUDGET'}))
    assert response.status=='NO_USABLE_CASE' and response.case_experience_bundle is None


@pytest.mark.asyncio
async def test_existing_patient_without_cutoff_has_missing_data_error(tmp_path):
    source=SummarySource(settings(tmp_path));commands=[]
    def read(sql,args=()):commands.append(sql);return [record()|{'summary_through_date':None}]
    source.read=read
    with pytest.raises(BoundaryError,match='SUMMARY_CUTOFF_MISSING'):await source.get('TEST_PATIENT')
    assert 'summary_through_date IS NOT NULL' not in commands[0]


def test_summary_snapshot_preserves_original_offsets_and_rejects_tampering():
    from case_experience.models import Timeline
    row=record()
    timeline=parse_summary(row)
    assert timeline.raw_source_snapshot['post_transfer_condition']==row['post_transfer_condition']
    for event in timeline.events:
        for ref in event.source_refs:
            assert timeline.raw_source_snapshot[ref.field][ref.source_start:ref.source_end]==ref.quote
    raw=timeline.model_dump(mode='json')
    restored=Timeline.model_validate(raw)
    assert restored.raw_source_snapshot==timeline.raw_source_snapshot
    raw['raw_source_snapshot']['post_transfer_condition']+='更改'
    with pytest.raises(ValueError,match='保留的源快照'):
        Timeline.model_validate(raw)
    raw=timeline.model_dump(mode='json')
    raw['events'][0]['source_refs'][0]['source_start']+=1
    with pytest.raises(ValueError,match='保留的源快照'):
        Timeline.model_validate(raw)


@pytest.mark.asyncio
async def test_context_retains_segment_dates_versions_and_separate_snapshot_time(tmp_path):
    from case_experience.models import BuildRequest
    from case_experience.matcher_retriever import query_documents
    source=SummarySource(settings(tmp_path))
    row=record('TEST_PATIENT')
    async def get(case):return parse_summary(row)
    source.get=get
    context=await source.context('TEST_PATIENT','2026-01-02T00:00:00+08:00')
    request=BuildRequest.model_validate(context)
    docs=query_documents(request)
    assert docs and all(d['available_at'] is None for d in docs)
    assert all(d['availability_basis']=='summary_snapshot' for d in docs)
    assert all(d['source_id'] and d['source_version'] for d in docs)
    assert all(datetime.fromisoformat(d['snapshot_at'])>request.query_anchor_time for d in docs)
    assert {d['document_time'][:10] for d in docs}=={'2026-01-01','2026-01-02'}
    assert all(d['document_time_basis']=='event_date' for d in docs if d['document_id']!='current_structured_state')
    assert all('回顾性摘要' not in d['text'] for d in docs)
    for d in docs:
        if d['document_id']!='current_structured_state':
            assert d['source_segments']
            assert all(any(text in str(row[field]) for field in ('post_transfer_condition','transfer_exam_results'))
                       for text in d['text'].splitlines())


@pytest.mark.asyncio
async def test_many_same_day_clauses_keep_all_segment_ids_without_exceeding_document_limit(tmp_path):
    from case_experience.models import BuildRequest
    from case_experience.matcher_retriever import query_documents
    source=SummarySource(settings(tmp_path))
    row=record('TEST_PATIENT')
    row['post_transfer_condition']='2026-01-01：'+''.join(f'检查项目{i}偏高。' for i in range(80))
    timeline=parse_summary(row)
    async def get(case):return timeline
    source.get=get
    request=BuildRequest.model_validate(await source.context('TEST_PATIENT'))
    docs=query_documents(request)
    assert len(docs)<30
    segments={segment for doc in docs for segment in doc['source_segments']}
    assert segments=={event.event_id for event in timeline.events if event.kind=='observation'}
    assert all(f'检查项目{i}偏高。' in '\n'.join(d['text'] for d in docs) for i in range(80))
    assert all(d['available_at'] is None for d in docs)
