from datetime import date
import importlib.util
from pathlib import Path


spec=importlib.util.spec_from_file_location('updated_batch',Path(__file__).parents[1]/'scripts/build_updated_patients.py')
batch=importlib.util.module_from_spec(spec)
spec.loader.exec_module(batch)


def test_batch_plan_covers_every_case_once_without_splitting_large_cases():
    cases=[{'case_key':str(i),'records':n} for i,n in enumerate([1,2,3,9,12,19,40])]
    groups=batch.batches(cases,record_limit=20,case_limit=3)
    assert sorted(case['case_key'] for group in groups for case in group)==[str(i) for i in range(7)]
    assert all(len(group)<=3 for group in groups)
    assert all(sum(case['records'] for case in group)<=20 or len(group)==1 for group in groups)
    assert any(group==[cases[-1]] for group in groups)
    assert batch.batches([])==[]


def test_today_filter_is_half_open_read_only_and_closes_connection():
    calls=[]
    class Connection:
        def cursor(self):return self
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def execute(self,sql,args=()):calls.append((sql,args))
        def fetchall(self):return [{'id':1}]
        def rollback(self):calls.append('rollback')
        def close(self):calls.append('close')
    class Source:
        class s:source_table='icu_disease_summary'
        def connect(self):return Connection()
    assert batch.source_rows(Source(),date(2026,10,28))==[{'id':1}]
    assert calls[0][0]=='START TRANSACTION READ ONLY'
    assert 'updated_at >= %s AND updated_at < %s' in calls[1][0]
    assert calls[1][1]==('2026-10-28','2026-10-29')
    assert calls[-2:]==['rollback','close']
    calls.clear()
    assert batch.source_rows(Source(),patients=[])==[]
    assert calls[-2:]==['rollback','close']
