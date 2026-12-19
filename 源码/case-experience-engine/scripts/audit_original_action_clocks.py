"""Find explicit treatment clocks in original progress notes, with private evidence."""
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from dotenv import dotenv_values
import pymysql

root=Path(AUDIT_ROOT)
sys.path.insert(0,'/data/.ce-remediation-20261111/candidate-076ba294d615/src')
from case_experience.record_parser import parse_rows, LOCAL_TZ

date_pattern=r'(?P<year>20\d{2})[年/-](?P<month>\d{1,2})[月/-](?P<day>\d{1,2})日?'
clock_pattern=r'(?P<hour>[01]?\d|2[0-3])[:：时](?P<minute>[0-5]\d)(?:[:：](?P<second>[0-5]\d))?分?'
clock=re.compile(r'(?<!\d)'+clock_pattern)
clocked_action=re.compile(r'^\s*(?:患者)?(?:于)?(?:'+date_pattern+r'\s*|(?P<today>今日|当日)\s*)'
    +clock_pattern+r'\s*(?:已)?(?P<verb>启动|开始|实施|给予|停用|停止|继续|行|予以)')
statuses={'EXECUTED','CONTINUED','STOPPED'}

env=dotenv_values('/data/case-experience-engine/.env')
db=pymysql.connect(host=env['CE_SOURCE_DB_HOST'],port=int(env.get('CE_SOURCE_DB_PORT') or 3306),
    user=env['CE_SOURCE_DB_USER'],password=env['CE_SOURCE_DB_PASSWORD'],database='medical_records',
    connect_timeout=8,read_timeout=60,cursorclass=pymysql.cursors.SSDictCursor)
counts=Counter()
matched=[]
seen=set()
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    cursor.execute("""SELECT id,patient_id,visit_date,operation_record FROM medical_records
        WHERE operation_record REGEXP '启动|开始|实施|给予|停用|停止|继续|予以' ORDER BY id""")
    for row in cursor:
        counts['original_rows_screened']+=1
        try: timeline,_=parse_rows(str(row['patient_id']),[row])
        except ValueError:
            counts['without_usable_progress_document']+=1
            continue
        for event in timeline.events:
            if event.kind!='treatment' or event.action_status not in statuses:continue
            counts['recorded_actions_screened']+=1
            if not clock.search(event.text):continue
            counts['action_clauses_with_a_clock']+=1
            match=clocked_action.match(event.text)
            if not match:
                counts['clock_not_explicitly_bound_to_action_and_date']+=1
                continue
            if len(list(clock.finditer(event.text)))!=1:
                counts['multiple_clocks_in_clause']+=1
                continue
            values=match.groupdict()
            try:
                day=event.recorded_at.date() if values['today'] else datetime(
                    int(values['year']),int(values['month']),int(values['day'])).date()
                stamp=datetime(day.year,day.month,day.day,int(values['hour']),int(values['minute']),
                               int(values['second'] or 0),tzinfo=LOCAL_TZ)
            except ValueError:
                counts['invalid_clock_or_date']+=1
                continue
            if stamp>event.recorded_at:
                counts['action_clock_after_document_clock']+=1
                continue
            if not values['today']:
                counts['explicit_calendar_date_and_clock']+=1
            else:
                counts['explicit_same_day_and_clock']+=1
            field=row['operation_record']
            ref=event.source_refs[0]
            start=field.find(ref.quote)
            if start<0 or field.find(ref.quote,start+1)>=0:
                counts['source_position_ambiguous']+=1
                continue
            assert ref.version==hashlib.sha256(field.encode()).hexdigest()
            key=(ref.record_id,start,stamp.isoformat())
            if key in seen:continue
            seen.add(key)
            counts['literal_clock_candidates']+=1
            if len(matched)<20:
                matched.append({'sample':len(matched)+1,'patient_id':str(row['patient_id']),
                    'action_clock':stamp.isoformat(),'document_clock':event.recorded_at.isoformat(),
                    'clock_expression':match[0],'event':event.model_dump(mode='json'),
                    'source_start':start,'source_end':start+len(ref.quote)})
    db.rollback()
result={'counts':dict(counts),'candidate_sample_size':len(matched),
        'scope':'conservative literal screening; candidate action clocks require contextual review'}
os.umask(0o077)
with (root/'clock_candidates.private.json').open('x') as stream:
    json.dump({'summary':result,'samples':matched},stream,ensure_ascii=False,indent=2)
print(json.dumps(result,indent=2))
