"""Correct legacy ready flags on current active-source extractions with zero facts."""
import fcntl
import json
import os
from pathlib import Path
import sys

import pymysql

live=Path('/data/clinical-trajectory-matcher')
root=Path('/data/.ce-remediation-20261110')
sys.path.insert(0,str(live/'src'))
from clinical_matcher.config import Settings

settings=Settings.load(live)
sources=settings.active_sources()
if not sources:
    raise ValueError('active_source_not_configured')
lock=os.open(root/'projection-reextraction.lock',os.O_CREAT|os.O_WRONLY,0o600)
fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
params=(settings.fingerprint(),*sources)
slots=','.join(['%s']*len(sources))
tables="""extracts e JOIN records r ON r.record_key=e.record_key
    AND r.content_hash=e.content_hash"""
conditions=f""" WHERE e.configuration=%s
      AND JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) IN ({slots})
      AND JSON_TYPE(JSON_EXTRACT(e.payload,'$.facts'))='ARRAY'
      AND JSON_LENGTH(JSON_EXTRACT(e.payload,'$.facts'))=0"""
ready=" AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.status'))='ready'"
warning='本次没有通过证据校验的事实，不代表未发生或已完成索引'
db=pymysql.connect(host=settings.state_db_host,port=settings.state_db_port,user=settings.state_db_user,
    password=settings.state_db_password,database=settings.state_db_name,connect_timeout=8,read_timeout=25)
with db, db.cursor() as cursor:
    cursor.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')")
    if cursor.fetchone()[0]:
        raise ValueError('active_matcher_jobs')
    cursor.execute('SELECT COUNT(*) FROM '+tables+conditions+ready,params)
    before=cursor.fetchone()[0]
    cursor.execute('UPDATE '+tables+"""
        SET e.payload=JSON_ARRAY_APPEND(JSON_SET(e.payload,'$.status','partial',
              '$.warnings',COALESCE(JSON_EXTRACT(e.payload,'$.warnings'),JSON_ARRAY())),
              '$.warnings',%s), e.updated_at=UTC_TIMESTAMP(6)
        """+conditions+ready,(warning,*params))
    updated=cursor.rowcount
    cursor.execute('SELECT COUNT(*) FROM '+tables+conditions+ready,params)
    after=cursor.fetchone()[0]
    if updated!=before or after:
        db.rollback()
        raise ValueError('empty_status_reconciliation_failed')
    db.commit()
print(json.dumps({'status':'OK','empty_ready_before':before,
    'changed_to_partial':updated,'empty_ready_after':after},indent=2))
