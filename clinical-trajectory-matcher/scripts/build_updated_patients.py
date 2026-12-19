"""One resumable pass over patients whose source summaries changed on a given day.

The source is read-only. The running matcher owns all paid builds and Qdrant writes.
"""
import argparse
from collections import Counter
from datetime import date, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import httpx

from clinical_matcher.config import Settings
from clinical_matcher.ingest import MySQLSource, identifier, normalize_row
from clinical_matcher.store import Store
from clinical_matcher.summary import project_summary


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def save(path, value):
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2,default=str))
    temporary.chmod(0o600)
    os.replace(temporary,path)


def source_rows(source, day=None, patients=None):
    connection=source.connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
            if patients is not None:
                if not patients:return []
                condition='patient_id IN ('+','.join(['%s']*len(patients))+')'
                args=patients
            else:
                condition='updated_at >= %s AND updated_at < %s'
                args=(str(day),str(day+timedelta(days=1)))
            cursor.execute('SELECT * FROM '+identifier(source.s.source_table)+' WHERE '+condition+' ORDER BY patient_id,id',args)
            return cursor.fetchall()
    finally:
        try:connection.rollback()
        finally:connection.close()


def batches(cases, record_limit=30, case_limit=4):
    groups=[];group=[];size=0
    for case in sorted(cases,key=lambda item:(item['records'],item['case_key'])):
        if group and (len(group)>=case_limit or size+case['records']>record_limit):
            groups.append(group);group=[];size=0
        group.append(case);size+=case['records']
    if group:groups.append(group)
    return groups


def verify_records(store, cases, configuration):
    keys=[case['case_key'] for case in cases]
    totals=Counter();facts_cases=0
    for start in range(0,len(keys),100):
        batch=keys[start:start+100]
        if not batch:continue
        with store.connection() as connection:
            rows=connection.execute('''SELECT r.case_key,
                COALESCE(JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.status')),'pending') status,
                COALESCE(JSON_LENGTH(JSON_EXTRACT(e.payload,'$.facts')),0) facts
                FROM records r LEFT JOIN extracts e ON e.record_key=r.record_key
                AND e.content_hash=r.content_hash AND e.configuration=%s
                WHERE r.case_key IN ('''+','.join(['%s']*len(batch))+')',[configuration,*batch]).fetchall()
        with_facts=set()
        for row in rows:
            totals['records']+=1;totals[row['status']]+=1;totals['facts']+=row['facts']
            if row['facts']:with_facts.add(row['case_key'])
        facts_cases+=len(with_facts)
    return {'records':totals['records'],'ready':totals['ready'],'partial':totals['partial'],
            'failed':totals['failed'],'pending':totals['pending'],'facts':totals['facts'],
            'case_stages_with_facts':facts_cases}


def run(args):
    os.umask(0o077)
    settings=Settings.load();source=MySQLSource(settings);store=Store(settings)
    output=args.output or settings.root/'data/daily-build'/str(args.date)
    output.mkdir(mode=0o700,parents=True,exist_ok=True)
    lock=(output/'runner.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    checkpoint=output/'progress.private.json'
    identity={'date':str(args.date),'source_host':settings.source_db_host,'source_port':settings.source_db_port,
              'source':source.source_name,'configuration':settings.fingerprint()}
    if checkpoint.exists():
        state=json.loads(checkpoint.read_text())
        if state['identity']!=identity:raise ValueError('Saved batch configuration differs; use a new output directory')
    else:
        raw=source_rows(source,args.date);accepted=[];invalid=[]
        for item in raw:
            try:
                row=normalize_row(item,source.source_name,settings.encounter_column)
                if row.input_kind!='summary':raise ValueError('Expected ICU summaries')
                project_summary(row);accepted.append(row)
            except (ValueError,TypeError,KeyError) as error:
                invalid.append({'record_id':str(item.get('id')),'error_type':type(error).__name__})
        patients=sorted({row.patient_id for row in accepted})
        sync=store.import_rows(accepted) if accepted else {}
        cases=[case for case in store.cases(settings.fingerprint(),settings.active_sources()) if case['patient_id'] in patients]
        plan=batches(cases,args.records_per_batch,args.cases_per_batch)
        state={'identity':identity,'started_at':now(),'status':'running','source_rows':len(raw),
               'patients':patients,'invalid_source_records':invalid,'source_hashes':{row.patient_id:row.content_hash for row in accepted},
               'sync':sync,'cases':cases,'record_count':sum(case['records'] for case in cases),
               'batches':[{'case_ids':[case['case_key'] for case in group],
                           'records':sum(case['records'] for case in group),'attempts':[]} for group in plan]}
        save(checkpoint,state)
    print('BATCH_SCOPE',json.dumps({'date':str(args.date),'patients':len(state['patients']),
          'case_stages':len(state['cases']),'records':state['record_count'],'batches':len(state['batches'])}),flush=True)
    if state['status'].startswith('completed'):
        print('ALREADY_COMPLETED',flush=True);return
    state.update(status='running',resumed_at=now());save(checkpoint,state)
    base=args.url or f'http://{settings.host}:{settings.port}'
    with httpx.Client(base_url=base,timeout=180,trust_env=False) as client:
        client.get('/api/healthz').raise_for_status()
        for index,batch in enumerate(state['batches']):
            while True:
                attempt=batch['attempts'][-1] if batch['attempts'] else None
                if attempt and attempt.get('status')=='completed':break
                if attempt and not attempt.get('job_id'):
                    raise RuntimeError('A previous submission has an unknown outcome; inspect jobs before resuming')
                if attempt is None or attempt.get('status') in ('failed','interrupted'):
                    if len(batch['attempts'])>=2:break
                    attempt={'status':'submitting','submitted_at':now()};batch['attempts'].append(attempt);save(checkpoint,state)
                    response=client.post('/api/build',json={'case_ids':batch['case_ids']});response.raise_for_status()
                    attempt.update(job_id=response.json()['job_id'],status='queued');save(checkpoint,state)
                    print('BUILD_SUBMITTED',index+1,len(state['batches']),attempt['job_id'],flush=True)
                deadline=time.monotonic()+args.job_timeout
                marker=None
                while True:
                    response=client.get('/api/jobs/'+attempt['job_id']);response.raise_for_status();job=response.json()
                    attempt.update(status=job['status'],progress=job.get('progress'),checked_at=now())
                    if job['status'] in ('completed','failed','interrupted'):
                        attempt.update(finished_at=now(),result=job.get('payload',{}));save(checkpoint,state)
                        print('BUILD_TERMINAL',index+1,job['status'],json.dumps(job.get('payload',{})),flush=True);break
                    save(checkpoint,state)
                    current=(job['status'],job.get('progress'))
                    if marker!=current:print('BUILD_PROGRESS',index+1,current,flush=True);marker=current
                    if time.monotonic()>deadline:raise TimeoutError('Job remains active; resume polling instead of resubmitting')
                    time.sleep(args.poll_seconds)
    state['verification']=verify_records(store,state['cases'],settings.fingerprint())
    current={row.patient_id:row.content_hash for row in
             (normalize_row(item,source.source_name,settings.encounter_column) for item in source_rows(source,patients=state['patients']))}
    state['source_changed_patients']=[pid for pid,value in state['source_hashes'].items() if current.get(pid)!=value]
    incomplete=sum(not batch['attempts'] or batch['attempts'][-1]['status']!='completed' for batch in state['batches'])
    issues=bool(incomplete or state['invalid_source_records'] or state['source_changed_patients'] or
                state['verification']['failed'] or state['verification']['pending'] or state['verification']['partial'])
    state.update(status='completed_with_issues' if issues else 'completed',finished_at=now())
    save(checkpoint,state)
    summary={key:state[key] for key in ('identity','started_at','finished_at','status','source_rows','record_count','verification')}
    summary.update(patients=len(state['patients']),case_stages=len(state['cases']),
                   batches=len(state['batches']),incomplete_batches=incomplete,
                   invalid_source_records=len(state['invalid_source_records']),source_changed_patients=len(state['source_changed_patients']))
    save(output/'summary.json',summary)
    print('PASS_FINISHED',json.dumps(summary,ensure_ascii=False),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date',required=True,type=date.fromisoformat)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--url')
    parser.add_argument('--records-per-batch',type=int,default=30)
    parser.add_argument('--cases-per-batch',type=int,default=4)
    parser.add_argument('--poll-seconds',type=float,default=15)
    parser.add_argument('--job-timeout',type=float,default=43200)
    arguments=parser.parse_args()
    if min(arguments.records_per_batch,arguments.cases_per_batch,arguments.poll_seconds,arguments.job_timeout)<=0:
        parser.error('Batch sizes and intervals must be positive')
    run(arguments)
