"""Extract verbatim decision reasons in twenty original treatment notes."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from dotenv import dotenv_values
import pymysql

directory=Path(__file__).parent
sys.path.insert(0,'/data/.ce-remediation-20261110/candidate-834d20ff478b/src')
sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from case_experience.record_parser import parse_rows
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.providers import Providers

v=dotenv_values('/data/case-experience-engine/.env')
s=Settings.load(Path('/data/clinical-trajectory-matcher'))
selected=[]
patients=set()
with pymysql.connect(host=v['CE_SOURCE_DB_HOST'],port=int(v.get('CE_SOURCE_DB_PORT') or 3306),
        user=v['CE_SOURCE_DB_USER'],password=v['CE_SOURCE_DB_PASSWORD'],database='medical_records',
        connect_timeout=8,read_timeout=30,cursorclass=pymysql.cursors.DictCursor) as db,db.cursor() as q:
    q.execute('START TRANSACTION READ ONLY')
    q.execute("""SELECT id,patient_id,visit_date,operation_record FROM medical_records
        WHERE operation_record REGEXP '开始|启动|停用|停止|继续|给予|已予'
        ORDER BY SHA2(CONCAT('decision-audit-20261111:',id),256) LIMIT 400""")
    for row in q.fetchall():
        if str(row['patient_id']) in patients:continue
        try:timeline,_=parse_rows(str(row['patient_id']),[row])
        except ValueError:continue
        action=next((e for e in timeline.events if e.kind=='treatment' and
            e.action_status in ('EXECUTED','CONTINUED','STOPPED')),None)
        if action is None:continue
        body=next((e for e in timeline.events if e.kind=='observation' and
            e.occurred_at==action.occurred_at and action.text in e.text),None)
        if body is None:continue
        selected.append({'source_row':row,'action':action.model_dump(mode='json'),
                         'document':body.model_dump(mode='json')})
        patients.add(str(row['patient_id']))
        if len(selected)==20:break
    db.rollback()
frozen=json.dumps(selected,ensure_ascii=False,sort_keys=True,default=str).encode()
(directory/'sources.private.json').write_bytes(frozen)
(directory/'sources.private.json').chmod(0o600)
system="""只核查所给原始病程文书是否明确记录指定治疗行动的理由。不要医学推理，不补写常见适应证。
只输出JSON：{"reason_documented":true或false,"reason_quote":"连续原文或空串","action_quote":"逐字复制指定行动"}
理由必须由原文明确将原因、目的或病情条件与该指定行动联系，不能将同段其他治疗理由移植。
未说明理由时false和空串。文书时间不是治疗实施时间，不生成小时窗口或治疗后因果。"""
async def main():
    provider=Providers(s,Store(s))
    counts=Counter()
    for index,item in enumerate(selected):
        action=item['action']
        document=item['document']['text']
        request={'document':document,'specified_action':action['text'],
                 'action_status':action['action_status'],'clock_basis':'document_timestamp'}
        try:
            async with asyncio.timeout(60):
                raw,model=await provider.chat(system,json.dumps(request,ensure_ascii=False),'verify')
            reason=raw.get('reason_quote')
            documented=raw.get('reason_documented')
            valid=(type(documented) is bool and isinstance(reason,str) and
                   raw.get('action_quote')==action['text'] and
                   ((documented and len(reason.strip())>=4 and reason in document) or
                    (not documented and reason=='')))
            if not valid:
                counts['source_validation_failed']+=1
            elif documented:
                counts['reason_quote_documented']+=1
            else:
                counts['reason_not_documented']+=1
            result={'sample':index+1,'source_reference_valid':valid,'reason_documented':documented if valid else None,
                    'actual_action_time_verified':False,'hour_windows':'NOT_GENERATED',
                    'source_version':action['source_refs'][0]['version'],
                    'reason_quote_sha256':hashlib.sha256(reason.encode()).hexdigest() if isinstance(reason,str) else None,
                    'review_basis':'automated literal source binding; clinical semantic review pending'}
            private={'request':request,'raw_model_output':raw,'result':result,'model':model}
            file=directory/(f'D{index+1:02d}.private.json')
            file.write_text(json.dumps(private,ensure_ascii=False,indent=2));file.chmod(0o600)
        except Exception as exc:
            counts['execution_failures']+=1
            result={'sample':index+1,'status':'ERROR','type':type(exc).__name__}
        print(json.dumps(result),flush=True)
    print(json.dumps({'status':'FINISHED','sources':len(selected),'source_sha256':hashlib.sha256(frozen).hexdigest(),
        'counts':dict(counts)}),flush=True)
asyncio.run(main())
