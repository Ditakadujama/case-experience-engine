"""Look for directly timed observations after the two reviewed original action labels."""
from collections import Counter
from datetime import datetime, timedelta
import json
from pathlib import Path
import re

from dotenv import dotenv_values
import pymysql

source=Path('/data/.ce-remediation-20261111/original-labeled-clock-review-v1')
labels=r'测量时间|监测时间|测定时间|采集时间|采样时间|采血时间|实际检查时间'
date=r'(?P<year>20\d{2})[年/-](?P<month>\d{1,2})[月/-](?P<day>\d{1,2})日?'
clock=r'(?P<hour>\d{1,2})[:：时](?P<minute>[0-5]\d)(?:[:：](?P<second>[0-5]\d))?分?'
clock_re=re.compile(r'(?<!\d)'+clock)
date_clock=re.compile(date+r'[ T\t]*'+clock)
direct_clock=re.compile(r'(?P<label>'+labels+r')[\s:：]{0,12}'+date+r'[ T\t]*'+clock)
fields=('monitor','checkout','instrument_test','operation_record','surgery_record')
env=dotenv_values('/data/case-experience-engine/.env')
db=pymysql.connect(host=env['CE_SOURCE_DB_HOST'],port=int(env.get('CE_SOURCE_DB_PORT') or 3306),
    user=env['CE_SOURCE_DB_USER'],password=env['CE_SOURCE_DB_PASSWORD'],database='chat_history02',
    connect_timeout=8,read_timeout=40,cursorclass=pymysql.cursors.DictCursor)
results=[]
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    for path in sorted(source.glob('A*.private.json')):
        record=json.loads(path.read_text())
        binding=record['source_binding']
        start=datetime.fromisoformat(binding['calendar_clock'])
        limit=start+timedelta(hours=72)
        cursor.execute('SELECT '+','.join(fields)+' FROM patient_info WHERE patient_id=%s AND date BETWEEN %s AND %s',
                       (binding['patient_id'],start.date(),limit.date()))
        rows=cursor.fetchall()
        by_field={}
        for field in fields:
            counts=Counter()
            for row in rows:
                value=row[field] or ''
                if not value.strip():continue
                counts['nonempty_fields']+=1
                counts['with_any_clock']+=bool(clock_re.search(value))
                counts['with_calendar_clock']+=bool(date_clock.search(value))
                for match in direct_clock.finditer(value):
                    parts=match.groupdict()
                    try: observed=datetime(*(int(parts[key] or 0) for key in
                        ('year','month','day','hour','minute','second')))
                    except ValueError:continue
                    if start<observed<=limit:
                        counts['explicit_measurement_labels_in_window']+=1
            by_field[field]=dict(counts)
        results.append({'sample':record['result']['sample'],'action_review_status':record['result']['status'],
            'patient_day_rows':len(rows),'by_field':by_field})
    db.rollback()
print(json.dumps({'samples':results,'database_writes':False,
    'scope':'literal observation-clock screening over five original fields; document clocks and dates alone do not establish observation time'},indent=2))
