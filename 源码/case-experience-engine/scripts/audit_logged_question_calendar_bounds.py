"""Freeze candidate patient summaries and audit recorded calendar-date bounds.

Calendar compatibility is not historical availability, an encounter match, or a
reconstructed clinical state. Do not move questions to a more convenient date.
"""
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
import pymysql
from case_experience.config import Settings
from case_experience.run_manifest import write_private
from case_experience.summary_source import FIELDS,parse_summary,snapshot_proof


def main():
    os.umask(0o077);os.chdir('/data/case-experience-engine')
    root=Path(OUTPUT);root.mkdir(mode=0o700,exist_ok=False)
    parent=root.parent/globals().get('CORPUS_DIRECTORY','logged-question-candidates-v1')
    source=parent/'questions.private.json'
    assert hashlib.sha256(source.read_bytes()).hexdigest()==json.loads((parent/'summary.json').read_text())['private_corpus_sha256']
    entries=json.loads(source.read_text());patients=sorted({e['source_row']['patient_id'] for e in entries})
    settings=Settings.load()
    db=pymysql.connect(host=settings.source_db_host,port=settings.source_db_port,user=settings.source_db_user,
        password=settings.source_db_password,database=settings.source_db_name,
        connect_timeout=8,read_timeout=30,cursorclass=pymysql.cursors.DictCursor)
    snapshots={};bounds={};failures=Counter()
    with db,db.cursor() as cursor:
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        for number,patient in enumerate(patients):
            cursor.execute(f'SELECT {FIELDS} FROM icu_disease_summary WHERE patient_id=%s '
                           'ORDER BY summary_through_date DESC,id DESC LIMIT 1',(patient,))
            row=cursor.fetchone()
            if not row:bounds[patient]={'status':'SOURCE_MISSING'};continue
            key=f'P{number+1:03d}'
            # Preserve the exact row selected by the production source ordering.
            saved=json.loads(json.dumps(row,ensure_ascii=False,default=str))
            snapshots[key]={'patient_id':patient,'row':saved,'proof':snapshot_proof(row)}
            try:
                timeline=parse_summary(row)
                days=sorted({e.occurred_at.date() for e in timeline.events})
                assert days
                bounds[patient]={'status':'PARSED','snapshot_key':key,'first_event_date':str(days[0]),
                    'last_event_date':str(days[-1]),'summary_through_date':str(row['summary_through_date']),
                    'dated_events':len(timeline.events)}
            except Exception as exc:
                failures[type(exc).__name__]+=1
                bounds[patient]={'status':'PARSE_FAILED','error_type':type(exc).__name__,'snapshot_key':key}
        db.rollback()
    results=[];counts=Counter()
    for entry in entries:
        bound=bounds[entry['source_row']['patient_id']]
        day=str(entry['source_row']['create_time'])[:10]
        datetime.strptime(day,'%Y-%m-%d')
        if bound['status']!='PARSED':status=bound['status']
        elif day<bound['first_event_date']:status='BEFORE_FIRST_DATED_EVENT'
        elif day>bound['summary_through_date']:status='AFTER_SUMMARY_CUTOFF'
        elif day>bound['last_event_date']:status='AFTER_LAST_EVENT_WITHIN_CUTOFF'
        else:status='WITHIN_RECORDED_EVENT_DATE_RANGE'
        counts[status]+=1
        results.append({'sample':entry['sample'],'recorded_calendar_date':day,'calendar_status':status,
                        'summary_bound':bound,'timezone_verified':False,
                        'historical_state_reconstructed':False,'strict_historical_eligible':False})
    write_private(root/'summary_snapshots.private.json',snapshots)
    write_private(root/'question_bounds.private.json',results)
    report={'status':'FINISHED','questions':len(entries),'patients':len(patients),
        'frozen_summary_rows':len(snapshots),'calendar_statuses':dict(counts),'parse_errors':dict(failures),
        'source_questions_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
        'summary_snapshots_sha256':hashlib.sha256((root/'summary_snapshots.private.json').read_bytes()).hexdigest(),
        'original_question_dates_changed':False,'historical_states_reconstructed':0,
        'timezone_verified':False,'encounter_identity_verified':False,'g6_questions_completed':0,
        'model_calls':False,'knowledge_calls':False,'source_database_writes':False,
        'scope':'same-patient calendar bounds against current cumulative summaries; not contemporaneous clinical state proof'}
    write_private(root/'summary.json',report);print(json.dumps(report))


if __name__=='__main__':main()
