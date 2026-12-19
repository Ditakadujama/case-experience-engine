from datetime import datetime, date
import hashlib
import httpx
import pytest
from case_experience.adapters import MatcherClient, ServiceError
from case_experience.app import create_app
from case_experience.config import Settings
from case_experience.demo import sample_request
from case_experience.matcher_retriever import MatcherRetriever, query_documents
from case_experience.summary_source import parse_summary, snapshot_proof, ZONE
from case_experience.models import Plan
from test_summary_source import record
from test_pipeline import engine,settings
import json


class Trace:
    def __init__(self):self.diagnostics={};self.files={}
    def save(self,name,value):self.files[name]=value


def test_document_dates_survive_and_future_headers_are_rejected():
    req=sample_request();req.query_anchor_time=datetime(2026,1,3,tzinfo=ZONE)
    req.current_patient_key_context.patient_summary='[DOC1 2026-01-01T10:00:00+08:00 病程]\n乳酸偏高'
    req.current_patient_key_context.recent_course='[DOC2 2026-01-02T10:00:00+08:00 病程]\n尿量减少'
    docs=query_documents(req)
    assert docs[0]['document_time']=='2026-01-01T10:00:00+08:00'
    assert docs[1]['text']=='尿量减少'
    req.current_patient_key_context.recent_course='[DOC3 2026-01-04T10:00:00+08:00 病程]\n未来结局'
    with pytest.raises(ValueError,match='截止'):query_documents(req)


async def test_live_app_never_constructs_local_index(tmp_path,monkeypatch):
    def forbidden(*args):raise AssertionError('live must not create an index')
    monkeypatch.setattr('case_experience.app.create_index',forbidden)
    app=create_app(Settings(mode='live',source_kind='icu_summary',source_db_name='test_db',data_dir=tmp_path/'data'))
    async with app.router.lifespan_context(app):
        assert app.state.index is None
        assert app.state.engine.retriever is not None
        assert not (tmp_path/'data').exists()


async def test_shared_recall_excludes_cohort_and_checks_source_version():
    row=record('HISTORY');timeline=parse_summary(row)
    proof={'record_id':str(row['id']),'patient_id':row['patient_id'],'summary_through_date':str(row['summary_through_date']),
           'post_transfer_condition_sha256':hashlib.sha256(row['post_transfer_condition'].encode()).hexdigest()}
    candidate={'patient_id':'HISTORY','anchor_date':'2026-01-01','source_snapshot':proof,
               'alignment':{'score':.9},'rerank_score':.8}
    class Matcher:
        async def recall(self,payload):
            assert payload['excluded_patient_ids']==['COHORT']
            assert payload['focus_terms']==['呼吸支持']
            assert 'doctor_question' not in payload
            return {'api_version':'experience-recall-v1','source':'test_db.icu_disease_summary','job_id':'job',
                    'recalled':3,'eligible_cases':100,'unindexed_cases':2,
                    'candidates':[candidate,{**candidate,'patient_id':'COHORT'}]}
    class Source:
        stale=False
        async def get_with_snapshot(self,pid):
            return timeline,({**proof,'record_id':'new'} if self.stale else proof)
    req=sample_request();req.excluded_patient_ids=['COHORT'];source=Source();trace=Trace()
    retriever=MatcherRetriever(Settings(source_kind='icu_summary',source_db_name='test_db'),Matcher(),source)
    plan=Plan(need_case_experience=True,task_description='test',case_goals=['TRAJECTORY'],
              focus=['呼吸支持'],case_utility_query='test')
    cases=await retriever.search(req,plan,trace)
    assert len(cases)==1 and cases[0].patient_id=='HISTORY'
    assert all(e.occurred_at.date()==date(2026,1,1) for e in cases[0].past_state)
    assert trace.files['matcher_source_rejections'][0]['patient_id']=='COHORT'
    source.stale=True
    assert await retriever.search(req,plan,trace)==[]
    assert '版本已变化' in trace.files['matcher_source_rejections'][0]['reason']


async def test_bridge_keeps_matcher_rank_separate_from_display_rank_with_explained_gaps():
    from case_experience.temporal import BoundaryError
    row=record('HISTORY');timeline=parse_summary(row)
    later_row=record('LATER');later_timeline=parse_summary(later_row)
    proof={'record_id':str(row['id']),'patient_id':row['patient_id'],'summary_through_date':str(row['summary_through_date']),
           'post_transfer_condition_sha256':hashlib.sha256(row['post_transfer_condition'].encode()).hexdigest()}
    later_proof={**proof,'record_id':str(later_row['id']),'patient_id':later_row['patient_id']}
    def candidate(pid,snapshot):return {'patient_id':pid,'anchor_date':'2026-01-01','source_snapshot':snapshot,
                                        'alignment':{'score':.9},'rerank_score':.8}
    class Matcher:
        async def recall(self,payload):
            return {'api_version':'experience-recall-v1','source':'test_db.icu_disease_summary','job_id':'job',
                    'recalled':4,'eligible_cases':100,'unindexed_cases':2,
                    'candidates':[candidate('HISTORY',proof),candidate('BROKEN',proof),
                                  candidate('HISTORY_TWIN',proof),candidate('LATER',later_proof)]}
    class Source:
        async def get_with_snapshot(self,pid):
            if pid=='BROKEN':raise BoundaryError('摘要版本无法读取')
            if pid=='LATER':return later_timeline,later_proof
            return timeline,proof
    trace=Trace()
    retriever=MatcherRetriever(Settings(source_kind='icu_summary',source_db_name='test_db'),Matcher(),Source())
    plan=Plan(need_case_experience=True,task_description='test',case_goals=['TRAJECTORY'],
              focus=['呼吸支持'],case_utility_query='test')
    cases=await retriever.search(sample_request(),plan,trace)
    # Two cases survive: matcher rank 1 and 4; the display index stays contiguous 1..2.
    assert [(case.matcher_rank,case.rank) for case in cases]==[(1,1),(4,2)]
    audit=trace.files['matcher_bridge_audit']
    assert [entry['disposition'] for entry in audit]==['kept','source_rejected','duplicate_patient','kept']
    assert [entry['matcher_rank'] for entry in audit]==[1,2,3,4]
    assert [entry['display_rank'] for entry in audit]==[1,None,None,2]
    assert audit[1]['reason']=='摘要版本无法读取'
    assert audit[2]['reason']=='同一患者已在更高名次返回'
    assert trace.diagnostics['matcher_bridge_rank_gaps']==[2,3]
    assert trace.diagnostics['matcher_bridge_dispositions']=={'kept':2,'source_rejected':1,'duplicate_patient':1}
    assert trace.files['matcher_source_rejections'][0]['matcher_rank']==2


async def test_question_and_plan_conditions_travel_to_the_matcher():
    """The plan's conditions must reach the matcher, and its audit must come back."""
    seen={}
    class Matcher:
        async def recall(self,payload):
            seen.update(payload)
            return {'api_version':'experience-recall-v1','source':'test_db.icu_disease_summary','job_id':'job',
                    'recalled':1,'eligible_cases':10,'unindexed_cases':0,'candidates':[],'focus':['发热'],
                    'condition_audit':[{'topic':'发热','priority':'primary','status':'FOUND_IN_QUERY',
                                        'query_concepts':['发热'],'fact_kinds':['symptom'],
                                        'first_loss_stage':None}]}
    class Source:
        async def get_with_snapshot(self,*args):raise AssertionError('no candidates expected')
    trace=Trace()
    retriever=MatcherRetriever(Settings(source_kind='icu_summary',source_db_name='test_db'),Matcher(),Source())
    plan=Plan(need_case_experience=True,task_description='发热原因分析',case_goals=['DIAGNOSTIC_CLUE'],
              focus=['发热','昏迷'],case_utility_query='寻找相似发热病例',
              comparison_requirements=[
                  {'topic':'发热','goals':['DIAGNOSTIC_CLUE'],'required_topics':['发热'],
                   'reason':'主要状态','priority':'primary'},
                  {'topic':'昏迷','goals':['DIAGNOSTIC_CLUE'],'required_topics':['昏迷'],
                   'reason':'背景','priority':'support'}])
    request=sample_request()
    assert await retriever.search(request,plan,trace)==[]
    assert seen['original_question']==request.doctor_question
    assert seen['comparison_purpose'].startswith('发热原因分析')
    assert seen['comparison_requirements']==[
        {'topic':'发热','goals':['DIAGNOSTIC_CLUE'],'required_topics':['发热'],'priority':'primary'},
        {'topic':'昏迷','goals':['DIAGNOSTIC_CLUE'],'required_topics':['昏迷'],'priority':'support'}]
    assert trace.files['matcher_condition_audit'][0]['first_loss_stage'] is None
    assert trace.diagnostics['matcher_condition_audit'][0]['priority']=='primary'
    assert trace.diagnostics['matcher_focus']==['发热']


async def test_matcher_call_without_a_plan_sends_empty_conditions():
    seen={}
    class Matcher:
        async def recall(self,payload):
            seen.update(payload)
            return {'api_version':'experience-recall-v1','source':'test_db.icu_disease_summary','job_id':'job',
                    'recalled':0,'eligible_cases':0,'unindexed_cases':0,'candidates':[]}
    class Source:
        async def get_with_snapshot(self,*args):raise AssertionError('no candidates expected')
    retriever=MatcherRetriever(Settings(source_kind='icu_summary',source_db_name='test_db'),Matcher(),Source())
    await retriever.search(sample_request(),None,Trace())
    assert seen['comparison_requirements']==[] and seen['comparison_purpose']==''
    assert seen['original_question']


async def test_failed_matcher_job_is_an_error_not_empty_recall():
    def handler(req):
        return httpx.Response(200,json={'job_id':'job'}) if req.method=='POST' else httpx.Response(200,json={'status':'failed','message':'抽取失败'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ServiceError,match='MATCHER_RECALL_FAILED') as failure:
            await MatcherClient(Settings(),client).recall({'documents':[]})
        assert failure.value.details=={'matcher_job_id':'job','matcher_job_status':'failed'}


async def test_recall_input_is_saved_before_dependency_failure():
    class Matcher:
        seen=None
        async def recall(self,payload):
            self.seen=payload
            raise ServiceError('MATCHER_RECALL_FAILED',details={'matcher_job_id':'SYNTHETIC_JOB'})
    class Source:
        async def get_with_snapshot(self,*args):raise AssertionError('No source fetch after failed recall')
    matcher=Matcher();trace=Trace();request=sample_request()
    retriever=MatcherRetriever(Settings(source_kind='icu_summary'),matcher,Source())
    with pytest.raises(ServiceError):await retriever.search(request,None,trace)
    assert trace.files['matcher_recall_request']==matcher.seen
    assert matcher.seen['query_patient_id']==request.query_patient_id
    assert matcher.seen['documents']==query_documents(request)
    assert 'matcher_recall' not in trace.files


async def test_failed_build_preserves_dependency_job_correlation(engine,settings):
    class Failed:
        async def search(self,*args):
            raise ServiceError('MATCHER_RECALL_FAILED',details={
                'matcher_job_id':'SYNTHETIC_JOB','matcher_job_status':'failed'})
    engine.retriever=Failed()
    result=await engine.build(sample_request())
    assert result.status=='FAILED'
    failure=json.loads((settings.runs_dir/result.trace_id/'failure.json').read_text())
    assert failure['dependency_details']=={'matcher_job_id':'SYNTHETIC_JOB','matcher_job_status':'failed'}


async def test_broad_client_uses_independent_route_and_default_route_stays_strict():
    routes=[]
    def handler(req):
        if req.method=='POST':
            routes.append(req.url.path);return httpx.Response(202,json={'job_id':'job'})
        return httpx.Response(200,json={'status':'completed','payload':{'candidates':[]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        matcher=MatcherClient(Settings(),client)
        await matcher.recall({'documents':[]})
        await matcher.recall_broad({'documents':[]})
    assert routes==['/api/experience-recall','/api/experience-recall-broad']


@pytest.mark.parametrize('changed',['none','transfer_exam_results','transfer_before_or_reason','generated_at','missing_parent_ref'])
async def test_full_summary_proof_rejects_exam_background_and_timestamp_drift(changed):
    row=record('HISTORY')
    indexed={**snapshot_proof(row),'indexed_source_reference':{'record_key':'a'*24,'content_hash':'b'*64}}
    latest=dict(row)
    if changed in ('transfer_exam_results','transfer_before_or_reason'):
        latest[changed]='2026-01-02：该字段已更新。'
    elif changed=='generated_at':latest['generated_at']=datetime(2026,2,3)
    elif changed=='missing_parent_ref':indexed.pop('indexed_source_reference')
    class Source:
        async def get_with_snapshot(self,pid):
            return parse_summary(latest),snapshot_proof(latest)
    class Matcher:
        async def recall(self,payload):
            return {'api_version':'experience-recall-v1','source':'test_db.icu_disease_summary','job_id':'job',
                'recalled':1,'eligible_cases':1,'unindexed_cases':0,'candidates':[{
                    'patient_id':'HISTORY','anchor_date':'2026-01-01','source_snapshot':indexed,
                    'alignment':{'score':.9},'rerank_score':.8}]}
    trace=Trace()
    retriever=MatcherRetriever(Settings(source_kind='icu_summary',source_db_name='test_db'),Matcher(),Source())
    cases=await retriever.search(sample_request(),None,trace)
    assert bool(cases) is (changed=='none')
    if changed=='none':
        assert trace.files['matcher_recall']['candidates'][0]['source_snapshot']['indexed_source_reference']=={
            'record_key':'a'*24,'content_hash':'b'*64}
    else:
        assert trace.diagnostics['matcher_local_source_rejected_count']==1
