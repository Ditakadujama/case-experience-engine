"""Migrate stored summary projections and rebind eligible facts atomically per summary."""
from collections import Counter
import json
import fcntl
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

import pymysql

live = Path('/data/clinical-trajectory-matcher')
module_root=Path(globals().get('STAGE',live))
sys.path.insert(0,str(module_root/'src'))
sys.path.append(str(live/'.venv/lib/python3.12/site-packages'))
from clinical_matcher.config import Settings
from clinical_matcher.models import ArchiveRow, ExtractedRecord
from clinical_matcher.summary import PARSER_VERSION, project_summary
from clinical_matcher.reuse import rebind
from clinical_matcher.store import now

settings = Settings.load(live)
if PARSER_VERSION != globals().get('TARGET_VERSION','summary-projection-2') or not settings.active_sources():
    raise ValueError('wrong_parser_or_source')
configuration = settings.fingerprint()
source = settings.active_sources()[0]
counts = Counter()


def migrate(cursor, group, raw, journal):
    # Lock the source head before locking its members, matching normal import order.
    cursor.execute('SELECT record_key,content_hash FROM summary_heads WHERE parent_key=%s FOR UPDATE', (group,))
    if cursor.fetchone() != (raw.record_key,raw.content_hash):
        return 'source_changed'
    cursor.execute("""SELECT r.record_key,r.content_hash,r.payload,e.payload,
        v.content_hash IS NOT NULL FROM summary_members m
        JOIN records r ON r.record_key=m.record_key
        LEFT JOIN extracts e ON e.record_key=r.record_key AND e.content_hash=r.content_hash
            AND e.configuration=%s
        LEFT JOIN record_versions v ON v.record_key=r.record_key AND v.content_hash=r.content_hash
        WHERE m.parent_key=%s ORDER BY r.record_key FOR UPDATE""", (configuration,group))
    rows = cursor.fetchall()
    before = {key:(digest, ArchiveRow.model_validate_json(payload), saved, versioned)
              for key,digest,payload,saved,versioned in rows}
    after = {row.record_key:row for row in project_summary(raw)}
    if before.keys() != after.keys():
        return 'day_keys_changed'
    if any(not item[3] for item in before.values()):
        return 'previous_version_missing'
    modified = [(key, before[key], row) for key,row in after.items() if before[key][0] != row.content_hash]
    if not modified:
        return 'already_current'
    if any(item[1].metadata.get('parser_version') != globals().get('PREVIOUS_VERSION','summary-projection-1') for _,item,_ in modified):
        return 'unexpected_previous_version'
    excluded = {'content_hash':True,'metadata':{'parser_version'}}
    changed = sum(old.model_dump(exclude=excluded) != row.model_dump(exclude=excluded)
                  for _,(_,old,_,_),row in modified)
    clinical_changed=sum(old.fields!=row.fields for _,(_,old,_,_),row in modified)
    if CHANGED_ONLY and not changed:
        return 'unchanged_content_skipped'

    # Prior immutable versions remain in MySQL. Journal the exact rollback
    # pointers before mutation, without recording any medical text.
    journal.write(json.dumps({'group':group,'before_after':[
        [key,item[0],row.content_hash] for key,item,row in modified]})+'\n')
    journal.flush()
    os.fsync(journal.fileno())
    local = Counter()
    for key,(old_hash,old,extract,_),row in modified:
        timestamp = now()
        payload = row.model_dump_json()
        cursor.execute('''INSERT IGNORE INTO record_versions(record_key,content_hash,payload,captured_at)
            VALUES(%s,%s,%s,%s)''',(key,row.content_hash,payload,timestamp))
        cursor.execute('''UPDATE records SET case_key=%s,patient_key=%s,archive_date=%s,
            content_hash=%s,payload=%s WHERE record_key=%s AND content_hash=%s''',
            (row.case_key,row.patient_key,row.archive_date,row.content_hash,payload,key,old_hash))
        if cursor.rowcount != 1:
            raise ValueError('record_changed_during_migration')
        if not extract:
            continue
        extraction=ExtractedRecord.model_validate_json(extract)
        if extraction.status not in ('ready','partial'):
            local['nonusable_old_extracts'] += 1
            continue
        try:
            result=rebind(old,row,extraction,configuration)
        except (ValueError,TypeError,KeyError):
            local['requires_reextraction'] += 1
            continue
        cursor.execute('''INSERT IGNORE INTO extracts(record_key,content_hash,configuration,payload,updated_at)
            VALUES(%s,%s,%s,%s,%s)''',(key,row.content_hash,configuration,result.model_dump_json(),timestamp))
        local['rebound_extracts'] += 1
    local.update(days_updated=len(modified),days_with_payload_changes=changed,
                 days_with_clinical_fields_changed=clinical_changed)
    return local


db = pymysql.connect(host=settings.state_db_host,port=settings.state_db_port,
    user=settings.state_db_user,password=settings.state_db_password,database=settings.state_db_name,
    connect_timeout=8,read_timeout=30,write_timeout=30)
journal_root=Path(globals().get('JOURNAL_ROOT','/data/.ce-remediation-20261110'))
lock_fd = os.open(journal_root/'projection-migration.lock', os.O_CREAT|os.O_WRONLY, 0o600)
fcntl.flock(lock_fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
last=''
with db, db.cursor() as cursor, NamedTemporaryFile(mode='w', prefix='projection-journal-',
        suffix='.jsonl', dir=journal_root, delete=False) as journal:
    cursor.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')")
    if cursor.fetchone()[0]:
        raise ValueError('active_matcher_jobs')
    db.rollback()
    while counts['groups_migrated'] < MAX_GROUPS:
        cursor.execute("""SELECT h.parent_key,v.payload FROM summary_heads h JOIN record_versions v
            ON v.record_key=h.record_key AND v.content_hash=h.content_hash
            WHERE h.parent_key>%s AND JSON_UNQUOTE(JSON_EXTRACT(v.payload,'$.source'))=%s
            ORDER BY h.parent_key LIMIT 50""",(last,source))
        page=cursor.fetchall()
        db.rollback()
        if not page:
            break
        for group,payload in page:
            last=group
            result=migrate(cursor,group,ArchiveRow.model_validate_json(payload),journal)
            if isinstance(result, str):
                db.rollback()
                counts[result]+=1
            else:
                db.commit()
                counts.update(result)
                counts['groups_migrated']+=1
                if counts['groups_migrated'] % 250 == 0:
                    print(json.dumps({'status':'RUNNING','counts':dict(counts)}),flush=True)
            if counts['groups_migrated']>=MAX_GROUPS:
                break
    output={'status':'OK','counts':dict(counts),'journal':Path(journal.name).name}
print(json.dumps(output,indent=2))
