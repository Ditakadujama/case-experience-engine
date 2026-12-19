"""Behavior and concurrency checks for the optimized request hot paths."""
import asyncio
import json
import os
import sqlite3
import threading
from datetime import timedelta, datetime

import httpx
import pytest

from case_experience.app import create_app
from case_experience.audit import latest_successful, metrics
from case_experience.config import Settings
from case_experience.demo import ANCHOR, demo_timelines
from case_experience.engine import followup_events
from case_experience.summary_source import SummarySource, parse_summary
from test_summary_source import record


@pytest.mark.parametrize('basis',['source_timestamp','document_timestamp','summary_event_date'])
@pytest.mark.parametrize('goals,extra',[
    ({'TRAJECTORY'},[]),
    ({'RESPONSE_PATTERN'},['treatment']),
    ({'OUTCOME_REFERENCE'},['outcome']),
])
def test_followup_filter_preserves_boundary_kind_and_time_basis(basis,goals,extra):
    template=next(demo_timelines(1)).events[0]
    def event(identifier,hours,kind='observation',available_hours=None):
        return template.model_copy(update={
            'event_id':identifier,'kind':kind,'time_basis':basis,
            'treatment_ref':identifier if kind=='treatment' else None,
            'occurred_at':ANCHOR+timedelta(hours=hours),
            'available_at':ANCHOR+timedelta(hours=available_hours if available_hours is not None else hours)})
    events=[event('early',6),event('boundary',24),event('outside',24+1/3600),
            event('delayed',6,available_hours=48),event('treatment',6,'treatment'),event('outcome',6,'outcome')]
    expected=['early','boundary']+(['delayed'] if basis=='summary_event_date' else [])+extra
    selected=followup_events(events,ANCHOR,goals,[6,24])
    assert [e.event_id for e in selected]==expected
    assert all(any(e is original for original in events) for e in selected)
    assert [e.event_id for e in followup_events(events,ANCHOR,goals,[])]==[
        'early','boundary','outside','delayed',*extra]


def test_metrics_keeps_mode_counts_percentiles_and_failures(tmp_path):
    assert metrics(tmp_path)=={'requests':0,'steps':{}}
    with sqlite3.connect(tmp_path/'metrics.sqlite3') as db:
        db.execute('CREATE TABLE metrics (status TEXT,mode TEXT,timings TEXT,errors TEXT)')
        db.executemany('INSERT INTO metrics VALUES (?,?,?,?)',[
            ('READY','demo',json.dumps({'recall':10,'total':20}),'{}'),
            ('TIMEOUT','demo',json.dumps({'recall':30,'total':40}),json.dumps({'recall':'TimeoutError'})),
            ('FAILED','demo',json.dumps({'recall':50,'total':60}),json.dumps({'recall':'ValueError'})),
            ('READY','live',json.dumps({'recall':100}),'{}'),
        ])
    result=metrics(tmp_path)
    assert result['requests']==4 and result['window']=='latest 10000'
    demo=result['groups']['demo']
    assert demo['requests']==3 and demo['statuses']=={'FAILED':1,'READY':1,'TIMEOUT':1}
    assert demo['steps']['recall']=={
        'failures':2,'timeout_count':1,'samples':3,'p50_ms':30,'p95_ms':50,'failure_rate':2/3}
    assert demo['steps']['total']['failure_rate']==0
    assert result['groups']['live']['steps']['recall']['p50_ms']==100


def test_saved_answers_skip_incomplete_files_and_preserve_filters(tmp_path):
    assert latest_successful(tmp_path,'live') is None
    def save(name,stamp,mode='live',patient='A',source='test.source',status='READY'):
        folder=tmp_path/name;folder.mkdir()
        result={'mode':mode,'data_source':source,'status':status,'experience':{'status':'READY'}}
        (folder/'00_question.json').write_text(json.dumps({'query_patient_id':patient}))
        path=folder/'answer_response.json';path.write_text(json.dumps(result))
        os.utime(path,(stamp,stamp))
        return path
    save('valid',1)
    save('other_patient',2,patient='B')
    save('other_source',3,source='other.source')
    save('other_mode',4,mode='demo')
    save('failed',5,status='FAILED')
    incomplete=save('incomplete',6);incomplete.write_text('{')
    malformed=save('malformed',7);malformed.write_text('null')
    null_experience=save('null_experience',8);null_experience.write_text(
        json.dumps({'mode':'live','status':'READY','experience':None}))
    # Reset mtimes after corrupting files so they are scanned first.
    for path in (incomplete,malformed,null_experience):os.utime(path,(9,9))
    assert latest_successful(tmp_path,'live','test.source','A')['request']['query_patient_id']=='A'
    assert latest_successful(tmp_path,'live','test.source')['request']['query_patient_id']=='B'
    assert latest_successful(tmp_path,'live','test.source','missing') is None
    assert latest_successful(tmp_path,'demo')['result']['mode']=='demo'
    save('new',10,patient='C')
    assert latest_successful(tmp_path,'live','test.source')['request']['query_patient_id']=='C'


@pytest.mark.parametrize('name,path,value',[
    ('metrics','/case-experience/v1/metrics',{'requests':0,'steps':{}}),
    ('read_latest_successful','/case-experience/v1/results/latest-successful',{'request':{},'result':{}}),
])
async def test_disk_backed_endpoints_allow_concurrent_health_requests(tmp_path,monkeypatch,name,path,value):
    started=threading.Event();release=threading.Event();worker_threads=[]
    loop_thread=threading.get_ident()
    def blocked_read(*args):
        worker_threads.append(threading.get_ident());started.set()
        assert release.wait(5),'background read was not released'
        return value
    monkeypatch.setattr('case_experience.app.'+name,blocked_read)
    app=create_app(Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs'))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            pending=asyncio.create_task(client.get(path))
            try:
                assert await asyncio.to_thread(started.wait,2)
                assert worker_threads[0]!=loop_thread
                response=await asyncio.wait_for(client.get('/healthz'),2)
                assert response.status_code==200 and not pending.done()
            finally:
                release.set()
                result=await pending
            assert result.status_code==200 and result.json()==value


async def test_summary_parsing_runs_in_worker_and_keeps_source_fresh(tmp_path,monkeypatch):
    source=SummarySource(Settings(source_db_name='test_db'))
    records=[record(),record()|{'updated_at':datetime(2026,2,3)}]
    source.read=lambda *args: [records.pop(0)]
    worker_threads=[];loop_thread=threading.get_ident()
    def parse(row):
        worker_threads.append(threading.get_ident())
        return parse_summary(row)
    monkeypatch.setattr('case_experience.summary_source.parse_summary',parse)
    first,_=await source.get_with_snapshot('TEST_PATIENT')
    second,_=await source.get_with_snapshot('TEST_PATIENT')
    assert all(identifier!=loop_thread for identifier in worker_threads)
    assert first.events[0].source_refs[0].version!=second.events[0].source_refs[0].version


@pytest.mark.parametrize('fail_after_cancel',[False,True])
async def test_cancelled_summary_read_keeps_slot_until_worker_finishes(fail_after_cancel):
    source=SummarySource(Settings(source_db_name='test_db',concurrency=1))
    started=threading.Event();release=threading.Event();finished=threading.Event()
    calls=[]
    def read(case_id):
        calls.append(case_id)
        if case_id=='FIRST':
            started.set()
            try:assert release.wait(5),'background read was not released'
            finally:finished.set()
            if fail_after_cancel:raise OSError('test cancelled worker failed')
        return parse_summary(record(case_id)),{}
    source._get_with_snapshot=read
    first=asyncio.create_task(source.get_with_snapshot('FIRST'))
    second=None
    try:
        assert await asyncio.to_thread(started.wait,2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(first,1)
        assert not finished.is_set()
        assert source.semaphore.locked(),'cancelled requests must not release an active DB slot'
        waiting=asyncio.create_task(source.get_with_snapshot('CANCELLED_WHILE_WAITING'))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):await waiting
        assert source.semaphore.locked() and calls==['FIRST']
        second=asyncio.create_task(source.get_with_snapshot('SECOND'))
        await asyncio.sleep(0)
        assert calls==['FIRST'] and not second.done()
        release.set()
        timeline,_=await asyncio.wait_for(second,2)
        assert timeline.patient_id=='SECOND' and finished.is_set()
        assert not source.semaphore.locked() and not source._reads
    finally:
        release.set()
        await asyncio.gather(first,*([second] if second else []),return_exceptions=True)
        assert await asyncio.to_thread(finished.wait,2)


async def test_summary_read_failure_releases_capacity_for_next_request():
    source=SummarySource(Settings(source_db_name='test_db',concurrency=1))
    def read(case_id):
        if case_id=='FAIL':raise OSError('test read failed')
        return parse_summary(record(case_id)),{}
    source._get_with_snapshot=read
    with pytest.raises(OSError,match='test read failed'):await source.get_with_snapshot('FAIL')
    timeline,_=await asyncio.wait_for(source.get_with_snapshot('NEXT'),2)
    assert timeline.patient_id=='NEXT' and not source.semaphore.locked()


def test_summary_connection_closes_even_when_rollback_fails(monkeypatch):
    calls=[]
    class Cursor:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def execute(self,*args):pass
        def fetchall(self):return []
    class Connection:
        def cursor(self):return Cursor()
        def rollback(self):raise OSError('test connection lost')
        def close(self):calls.append('closed')
    monkeypatch.setattr('case_experience.summary_source.pymysql.connect',lambda **kwargs:Connection())
    source=SummarySource(Settings(source_db_name='test_db'))
    with pytest.raises(OSError,match='test connection lost'):source.read('SELECT 1')
    assert calls==['closed']
