"""Inventory explicit clock labels in original surgical and monitoring fields."""
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re

from dotenv import dotenv_values
import pymysql

root=Path(AUDIT_ROOT)
labels={
    'action':r'手术开始时间|手术结束时间|切皮时间|麻醉开始时间|麻醉结束时间|体外循环开始时间|脱离体外循环时间|插管时间|拔管时间|治疗执行时间|实际执行时间|开始输注时间|透析开始时间',
    'observation':r'测量时间|监测时间|采集时间|测定时间',
}
stamp=r'(?P<year>20\d{2})[年/-](?P<month>\d{1,2})[月/-](?P<day>\d{1,2})日?[ T\t]+(?P<hour>\d{1,2})[:：](?P<minute>\d{2})(?:[:：](?P<second>\d{2}))?'
finders={key:re.compile(r'(?P<label>'+pattern+r')[\s：:]{0,15}'+stamp) for key,pattern in labels.items()}
fields=('surgery_record','monitor','operation_record')
tables=(('medical_records','medical_records','id'),('chat_history02','patient_info','info_id'))
env=dotenv_values('/data/case-experience-engine/.env')
connection=pymysql.connect(host=env['CE_SOURCE_DB_HOST'],port=int(env.get('CE_SOURCE_DB_PORT') or 3306),
    user=env['CE_SOURCE_DB_USER'],password=env['CE_SOURCE_DB_PASSWORD'],database='medical_records',
    connect_timeout=8,read_timeout=75,cursorclass=pymysql.cursors.SSDictCursor)
stats={}
samples=[]
with connection,connection.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    for schema,table,id_column in tables:
        counts=Counter()
        pattern='|'.join(labels.values())
        cursor.execute('SELECT '+id_column+',patient_id,'+','.join(fields)+' FROM '+schema+'.'+table+
                       ' WHERE '+' OR '.join(field+' REGEXP %s' for field in fields),[pattern]*len(fields))
        for row in cursor:
            counts['rows_with_clock_label']+=1
            for field in fields:
                text=row[field] or ''
                for kind,matcher in finders.items():
                    for match in matcher.finditer(text):
                        values=match.groupdict()
                        try:
                            parsed=datetime(*[int(values[key] or 0) for key in ('year','month','day','hour','minute','second')])
                        except ValueError:
                            counts['invalid_dates']+=1
                            continue
                        prefix=text[max(0,match.start()-12):match.start()]
                        if re.search(r'预计|计划|拟行|预约|拟于',prefix):
                            counts['planned_candidates']+=1
                            continue
                        counts[kind+'_calendar_clock_matches']+=1
                        counts[kind+'_matches_in_'+field]+=1
                        if len(samples)<30:
                            samples.append({'source':schema+'.'+table,'record_id':row[id_column],
                                'patient_id':row['patient_id'],'field':field,'field_sha256':hashlib.sha256(text.encode()).hexdigest(),
                                'source_start':match.start(),'source_end':match.end(),'exact_quote':match[0],
                                'calendar_clock':parsed.isoformat(),'kind':kind,
                                'context':text[max(0,match.start()-90):match.end()+160]})
        stats[schema+'.'+table]=dict(counts)
    connection.rollback()
result={'sources':stats,'private_candidates_saved':len(samples),
        'scope':'literal labeled timestamps in original text; action completion and observation linkage not yet adjudicated'}
os.umask(0o077)
with (root/'labeled_clocks.private.json').open('x') as stream:
    json.dump({'summary':result,'samples':samples},stream,ensure_ascii=False,indent=2)
print(json.dumps(result,indent=2))
