"""Audit twenty original-note action references without inventing decision times."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

from dotenv import dotenv_values
import pymysql
sys.path.insert(0,'/data/.ce-remediation-20261110/candidate-834d20ff478b/src')
from case_experience.record_parser import parse_rows

v=dotenv_values('/data/case-experience-engine/.env')
db=pymysql.connect(host=v['CE_SOURCE_DB_HOST'],port=int(v.get('CE_SOURCE_DB_PORT') or 3306),
    user=v['CE_SOURCE_DB_USER'],password=v['CE_SOURCE_DB_PASSWORD'],database='medical_records',
    connect_timeout=8,read_timeout=30,cursorclass=pymysql.cursors.DictCursor)
counts=Counter()
samples=[]
patients=set()
with db,db.cursor() as q:
    q.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    q.execute("""SELECT id,patient_id,visit_date,operation_record FROM medical_records
        WHERE operation_record REGEXP '开始|启动|停用|停止|继续|给予|已予'
        ORDER BY SHA2(CONCAT('decision-audit-20261111:',id),256) LIMIT 400""")
    for row in q.fetchall():
        if str(row['patient_id']) in patients:
            continue
        counts['rows_examined']+=1
        try:timeline,limitations=parse_rows(str(row['patient_id']),[row])
        except ValueError:
            counts['rows_without_parseable_timestamped_note']+=1
            continue
        for event in timeline.events:
            if event.kind!='treatment' or event.action_status not in ('EXECUTED','CONTINUED','STOPPED'):
                continue
            for ref in event.source_refs:
                assert ref.quote in row['operation_record']
                assert ref.version==hashlib.sha256(row['operation_record'].encode()).hexdigest()
                assert ref.record_id==str(row['id']) and ref.verification_status=='original_record'
            assert event.time_basis=='document_timestamp'
            counts['original_action_references_verified']+=1
            counts['status_'+event.action_status]+=1
            counts['without_verified_action_clock']+=1
            counts['hour_windows_not_supported']+=4
            samples.append({'sample':len(samples)+1,'source_record_sha256':hashlib.sha256(str(row['id']).encode()).hexdigest(),
                'action_status':event.action_status,'source_quote_bound':True,'source_version_bound':True,
                'clock_basis':event.time_basis,'precise_decision_time':None,
                'documented_reason':'NOT_SEMANTICALLY_REVIEWED',
                '6_24_48_72h_windows':'MISSING_VERIFIED_ACTION_TIME'})
            patients.add(str(row['patient_id']))
            break
        if len(samples)==20:
            break
    db.rollback()
print(json.dumps({'counts':dict(counts),'samples':samples,
    'scope':'original documented action evidence; decision rationale and actual action time not inferred'},indent=2))
