from dataclasses import replace
import time
from fastapi.testclient import TestClient
from clinical_matcher.app import create_app
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.ingest import normalize_row
from clinical_matcher.models import ExtractedRecord
from clinical_matcher.engine import Engine
from test_engine import put_case, OptimisticProvider


def wait_job(client,job_id):
    for _ in range(100):
        job=client.get('/api/jobs/'+job_id).json()
        if job['status'] in {'completed','failed','interrupted'}:return job
        time.sleep(.02)
    raise AssertionError('Job did not terminate')


def test_fastapi_database_only_evidence_version_errors_and_origin(tmp_path):
    s=replace(Settings(),database=tmp_path/'db')
    with TestClient(create_app(s)) as client:
        assert client.get('/').status_code==200
        assert client.get('/static/app.js').status_code==200
        assert client.get('/api/healthz').json()['ok']
        assert client.post('/api/import/csv').status_code==404
        assert client.post('/api/demo',headers={'Origin':'https://other.invalid'}).status_code==403
        st=client.app.state.store
        row=normalize_row({'id':'1','patient_id':'test','archive_date':'2026-01-01','progress_record':'左下肢无力。'})
        assert st.import_rows([row])['added']==1
        assert client.get('/api/evidence/'+row.record_key,params={'content_hash':row.content_hash}).json()['fields']['progress_record']=='左下肢无力。'
        st.import_rows([normalize_row({'id':'1','patient_id':'test','archive_date':'2026-01-01','progress_record':'左下肢疼痛。'})])
        assert client.get('/api/evidence/'+row.record_key,params={'content_hash':row.content_hash}).json()['fields']['progress_record']=='左下肢无力。'
        assert client.get('/api/results/missing').status_code==404
        assert client.post('/api/search',json={'case_id':row.case_key,'cutoff':'invalid'}).status_code==422
        assert client.get('/api/cases',params={'from_start_date':'invalid'}).status_code==422
        assert client.get('/api/cases/'+row.case_key,params={'cutoff':'invalid'}).status_code==422
        response=client.post('/api/search',json={'case_id':row.case_key,'cutoff':'2026-01-01'})
        assert response.status_code==202
        assert wait_job(client,response.json()['job_id'])['status']=='failed'
        assert client.get('/api/evaluation').json()['failed_or_interrupted_search_jobs']==1


def test_health_and_job_polling_respond_while_cases_load(tmp_path,make_fact,monkeypatch):
    from threading import Event
    started=Event();release=Event()
    original=Engine.load_cases
    def loading(self,*args):
        started.set()
        assert release.wait(3), 'Case loading blocked the API event loop'
        return original(self,*args)
    monkeypatch.setattr(Engine,'load_cases',loading)
    s=replace(Settings(),database=tmp_path/'db');st=Store(s.database)
    cid=put_case(st,s,make_fact,'q',['stable'])
    with TestClient(create_app(s,OptimisticProvider())) as client:
        try:
            job_id=client.post('/api/search',json={'case_id':cid,'cutoff':'2026-01-01'}).json()['job_id']
            assert started.wait(1)
            assert client.get('/api/healthz').json()['ok']
            assert client.get('/api/jobs/'+job_id).json()['status']=='running'
        finally:release.set()
        assert wait_job(client,job_id)['status']=='completed'


def test_restart_marks_unfinished_jobs_and_demo_is_explicit(tmp_path):
    s=replace(Settings(),database=tmp_path/'db');st=Store(s.database);job=st.job_create('build')
    with TestClient(create_app(s)) as client:
        assert client.get('/api/jobs/'+job).json()['status']=='interrupted'
        assert client.post('/api/demo').json()['dataset']=='synthetic'
        cases=client.get('/api/cases').json()
        assert len(cases)==8 and all(c['dataset']=='synthetic' and c['label'].startswith('演示') for c in cases)


def test_http_search_and_feedback_are_persistent(tmp_path,make_fact):
    s=replace(Settings(),database=tmp_path/'db');st=Store(s.database)
    query=put_case(st,s,make_fact,'q',['stable','improving'])
    candidate=put_case(st,s,make_fact,'c',['stable','improving'])
    with TestClient(create_app(s,OptimisticProvider())) as client:
        response=client.post('/api/search',json={'case_id':query,'cutoff':'2026-01-02'})
        job=wait_job(client,response.json()['job_id'])
        assert job['status']=='completed' and job['payload']['candidates'][0]['group']=='strict'
        result_id=job['payload']['id']
        assert client.post('/api/feedback',json={'result_id':result_id,'candidate_id':candidate,'verdict':'acceptable'}).status_code==200
    with TestClient(create_app(s,OptimisticProvider())) as client:
        assert client.get('/api/results/'+result_id).json()['feedback'][0]['verdict']=='acceptable'
        assert client.get('/api/evaluation').json()['strategies'][0]['acceptance']==1


def test_result_query_preserves_all_input_versions_after_rebuild(tmp_path,make_fact):
    s=replace(Settings(),database=tmp_path/'db');st=Store(s.database)
    query=put_case(st,s,make_fact,'q',['stable','improving','critical'])
    put_case(st,s,make_fact,'c',['stable','improving'])
    empty=normalize_row({'id':'q-empty','patient_id':'q','archive_date':'2026-01-01','progress_record':'本次归档摘录不完整。'})
    st.import_rows([empty])
    st.save_extract(empty,ExtractedRecord(record_key=empty.record_key,configuration=s.fingerprint(),
                                        facts=[],status='failed',warnings=['抽取未完成']))
    with TestClient(create_app(s,OptimisticProvider())) as client:
        response=client.post('/api/search',json={'case_id':query,'cutoff':'2026-01-02'})
        job=wait_job(client,response.json()['job_id']);assert job['status']=='completed'
        result=job['payload'];url='/api/results/'+result['id']+'/query'
        before=client.get(url).json()
        assert before['snapshot_complete'] and len(before['records'])==3
        assert all(r['date']<='2026-01-02' for r in before['records'])
        failed=next(r for r in before['records'] if r['record_key']==empty.record_key)
        assert failed['status']=='failed' and failed['warnings']==['抽取未完成'] and not failed['facts']
        assert len(result['candidates'][0]['records'])==2
        put_case(st,s,make_fact,'q',['critical','resolved','stable'])
        st.import_rows([normalize_row({'id':'q-empty','patient_id':'q','archive_date':'2026-01-01','progress_record':'更新后的归档。'})])
        current=client.get('/api/cases/'+query,params={'cutoff':'2026-01-02'}).json()
        assert current['records']!=before['records']
        assert client.get(url).json()==before
    with TestClient(create_app(s)) as client:
        assert client.get(url).json()==before
        assert client.get('/api/results/absent/query').status_code==404


def test_legacy_and_missing_snapshots_never_substitute_current_input(tmp_path,make_fact):
    s=replace(Settings(),database=tmp_path/'db');st=Store(s.database)
    query=put_case(st,s,make_fact,'q',['stable','improving'])
    with TestClient(create_app(s,OptimisticProvider())) as client:
        job=wait_job(client,client.post('/api/search',json={'case_id':query,'cutoff':'2026-01-02'}).json()['job_id'])
        result=job['payload'];old_rows=st.rows(query)
        put_case(st,s,make_fact,'q',['critical','resolved'])
        legacy={k:v for k,v in result.items() if k!='query_records'}
        legacy=st.save_result(legacy)
        restored=client.get('/api/results/'+legacy['id']+'/query').json()
        assert not restored['snapshot_complete'] and restored['warnings']
        assert [r['fields'] for r in restored['records']]==[r.fields for r in old_rows]
        assert all(r['status']=='historical' for r in restored['records'])
        missing=old_rows[0]
        with st.connection() as c:
            c.execute('DELETE FROM record_versions WHERE record_key=? AND content_hash=?',(missing.record_key,missing.content_hash))
        restored=client.get('/api/results/'+result['id']+'/query').json()
        assert not restored['snapshot_complete']
        first=restored['records'][0]
        assert first['fields']=={} and not first['source_available'] and first['warnings']
        assert first['facts'][0]['state']=='stable'
