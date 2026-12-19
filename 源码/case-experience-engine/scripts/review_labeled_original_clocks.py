"""Verify exact clock candidates against their unchanged original note and context."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from dotenv import dotenv_values
import pymysql

root=Path(__file__).resolve().parent
source=Path('/data/.ce-remediation-20261111/original-labeled-clock-audit/labeled_clocks.private.json')
os.umask(0o077)
sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
from clinical_matcher.config import Settings
from clinical_matcher.providers import Providers
from clinical_matcher.store import Store

settings=Settings.load(Path('/data/clinical-trajectory-matcher'))
provider=Providers(settings,Store(settings))
env=dotenv_values('/data/case-experience-engine/.env')
header=re.compile(r'[\u4e00-\u9fffA-Za-z]{2,24}-\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}')
clock=re.compile(r'20\d{2}[年/-]\d{1,2}[月/-]\d{1,2}日?[ T\t]+\d{1,2}[:：]\d{2}')
PROMPT='''核对指定时间标签是否是同一临床行动实际发生的时点。只看原始文书，不做诊疗推断。
区分已实施、拟实施、文书签署、预约及模板。已实施必须有该行动完成或进行的明确原文，单有时间标签、手术名称或拟定方案不足。
输出JSON：{"verdict":"EXECUTED_AT_LABELED_TIME或PLANNED或DOCUMENT_CLOCK或UNVERIFIED","clock_quote":"逐字复制指定标签","execution_quote":"同文书另一处证明该动作实际发生的连续原文或空串"}。
仅在标签明确指向该已实施行动时使用EXECUTED_AT_LABELED_TIME。无明确实际发生证据时保留UNVERIFIED。'''

def load_records():
    candidates=json.loads(source.read_text())['samples']
    connection=pymysql.connect(host=env['CE_SOURCE_DB_HOST'],port=int(env.get('CE_SOURCE_DB_PORT') or 3306),
        user=env['CE_SOURCE_DB_USER'],password=env['CE_SOURCE_DB_PASSWORD'],database='chat_history02',
        connect_timeout=8,read_timeout=35,cursorclass=pymysql.cursors.DictCursor)
    rows=[]
    with connection,connection.cursor() as cursor:
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        for sample in candidates:
            if sample['source']!='chat_history02.patient_info' or sample['field']!='operation_record':
                rows.append((sample,None,{}));continue
            cursor.execute('SELECT patient_id,operation_record FROM patient_info WHERE info_id=%s',(sample['record_id'],))
            row=cursor.fetchone()
            field=row['operation_record'] if row else ''
            start,end=sample['source_start'],sample['source_end']
            if not row or row['patient_id']!=sample['patient_id'] or (
                hashlib.sha256(field.encode()).hexdigest()!=sample['field_sha256']
                or field[start:end]!=sample['exact_quote']):
                rows.append((sample,None,{}));continue
            boundaries=[match.start() for match in header.finditer(field)]
            begin=max((offset for offset in boundaries if offset<=start),default=0)
            finish=min((offset for offset in boundaries if offset>=end),default=len(field))
            observed=datetime.fromisoformat(sample['calendar_clock'])
            cursor.execute("""SELECT monitor FROM patient_info WHERE patient_id=%s AND date BETWEEN %s AND %s""",
                           (sample['patient_id'],observed.date(),(observed+timedelta(hours=72)).date()))
            monitor=[record['monitor'] for record in cursor.fetchall() if record['monitor']]
            coverage={'same_patient_monitor_fields':len(monitor),
                      'monitor_fields_with_full_calendar_clock':sum(bool(clock.search(text)) for text in monitor)}
            rows.append((sample,field[begin:finish],coverage))
        connection.rollback()
    return rows

async def main():
    counts=Counter(); results=[]
    for index,(sample,document,coverage) in enumerate(load_records(),1):
        result={'sample':index,**coverage}
        private={'source_binding':sample}
        if not document:
            result['status']='ORIGINAL_BINDING_REJECTED'
        elif len(document)>23000:
            result['status']='ORIGINAL_DOCUMENT_OVER_BUDGET'
        else:
            payload={'specified_clock':sample['exact_quote'],'document':document}
            private['request']=payload
            try:
                async with asyncio.timeout(70):
                    reviewed,model=await provider.chat(PROMPT,json.dumps(payload,ensure_ascii=False),'verify')
                private.update(raw_model_output=reviewed,model=model)
                verdict=reviewed.get('verdict')
                proof=reviewed.get('execution_quote')
                valid=(reviewed.get('clock_quote')==sample['exact_quote']
                       and verdict in {'EXECUTED_AT_LABELED_TIME','PLANNED','DOCUMENT_CLOCK','UNVERIFIED'}
                       and isinstance(proof,str) and (not proof or proof in document))
                if verdict=='EXECUTED_AT_LABELED_TIME':
                    valid=valid and len(proof.strip())>=4 and proof not in sample['exact_quote']
                result['status']=verdict if valid else 'MODEL_REFERENCE_REJECTED'
            except Exception as exc:
                result.update(status='EXECUTION_ERROR',type=type(exc).__name__)
        counts[result['status']]+=1
        results.append(result)
        with (root/f'A{index:03d}.private.json').open('x') as stream:
            json.dump({**private,'result':result},stream,ensure_ascii=False,indent=2)
        print(json.dumps(result),flush=True)
    report={'status':'FINISHED','counts':dict(counts),'samples':results,
        'scope':'automated contextual check of documented action time; exact measurement windows remain unverified'}
    with (root/'summary.json').open('x') as stream:json.dump(report,stream,indent=2)
    print(json.dumps(report),flush=True)

asyncio.run(main())
