"""Validate original progress-note references against their exact source fields."""
from collections import Counter
import hashlib
import json
import sys

from dotenv import dotenv_values
import pymysql

sys.path.insert(0,STAGE+'/src')
from case_experience.record_parser import parse_rows

env=dotenv_values('/data/case-experience-engine/.env')
db=pymysql.connect(host=env['CE_SOURCE_DB_HOST'],port=int(env.get('CE_SOURCE_DB_PORT') or 3306),
    user=env['CE_SOURCE_DB_USER'],password=env['CE_SOURCE_DB_PASSWORD'],database='medical_records',
    connect_timeout=8,read_timeout=60,cursorclass=pymysql.cursors.SSDictCursor)
counts=Counter()
errors=Counter()
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    cursor.execute('SELECT id,patient_id,operation_record FROM medical_records ORDER BY id')
    for row in cursor:
        counts['original_rows']+=1
        try:timeline,_=parse_rows(str(row['patient_id']),[row])
        except ValueError:
            counts['without_parseable_progress_timeline']+=1
            continue
        counts['rows_with_parseable_progress_timeline']+=1
        text=row['operation_record']
        version=hashlib.sha256(text.encode()).hexdigest()
        for event in timeline.events:
            counts['events']+=1
            counts['treatment_events']+=event.kind=='treatment'
            for ref in event.source_refs:
                counts['refs']+=1
                if ref.source_start is None or ref.source_end is None or text[ref.source_start:ref.source_end]!=ref.quote:
                    errors['incorrect_positions']+=1
                if ref.record_id!=str(row['id']) or ref.version!=version or ref.field!='operation_record':
                    errors['incorrect_identity_or_version']+=1
                if event.time_basis!='document_timestamp':
                    errors['unexpected_time_basis']+=1
    db.rollback()
print(json.dumps({'status':'OK' if not errors else 'FAILED','counts':dict(counts),'errors':dict(errors),
    'scope':'original note literal quote positions and versions; document times only'},indent=2))
