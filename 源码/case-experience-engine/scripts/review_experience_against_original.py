"""Compare frozen experience claims with same-day original records on the server."""
import asyncio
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

root = Path(__file__).resolve().parent
replay = Path(globals().get('REPLAY_ROOT','/data/.ce-remediation-20261111/case-enabled-concurrency-v1'))
os.umask(0o077)
sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
from clinical_matcher.config import Settings
from clinical_matcher.providers import Providers
from clinical_matcher.store import Store

settings=Settings.load(Path('/data/clinical-trajectory-matcher'))
providers=Providers(settings,Store(settings))
env=dotenv_values('/data/case-experience-engine/.env')
fields=('chief_complaint','instrument_test','checkout','examine','doctor_advice','inspection_visit',
        'history_illness','surgery_record','monitor','operation_record')
preparation_counts=Counter()
PROMPT = '''审核历史病例经验片段与同一患者的同日原始资料。只审核原文是否支持指定陈述，不提供诊疗建议。
每个片段独立判断，所有片段都要输出。注意否定、计划、实际执行、日期、数值、单位、程度和复合陈述。
SUPPORTED仅用于原始资料明确支持片段中全部事实。PARTIAL用于只支持一部分事实。CONTRADICTED用于有明确相反原文。NOT_FOUND用于本次原始资料不足，缺失不代表未发生。
输出JSON对象 {"clauses":[{"id":"C001","verdict":"SUPPORTED/PARTIAL/CONTRADICTED/NOT_FOUND","citations":[{"document_id":"R001","quote":"连续逐字原文"}]}]}。
前三种判断必须给能说明判断的原文，至少一条。NOT_FOUND的citations为空。不使用外部常识或摘要本身作证据。'''

def load(path):
    return json.loads(path.read_text())

def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()

def prepare():
    items=[]
    db=pymysql.connect(host=env['CE_SOURCE_DB_HOST'],port=int(env.get('CE_SOURCE_DB_PORT') or 3306),
        user=env['CE_SOURCE_DB_USER'],password=env['CE_SOURCE_DB_PASSWORD'],database='chat_history02',
        connect_timeout=8,read_timeout=30,cursorclass=pymysql.cursors.DictCursor)
    with db,db.cursor() as cursor:
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        for trace in sorted((replay/'traces').iterdir()):
            if not (trace/globals().get('TRACE_MARKER','answer_response.json')).is_file():
                continue
            preparation_counts['trace_markers']+=1
            units_path=trace/globals().get('UNITS_FILE','08_case_experience_bundle.json')
            if not units_path.is_file():
                preparation_counts['traces_without_units']+=1
                continue
            bundle=load(units_path)
            timelines={value['case_id']:value for value in load(trace/'raw_timelines.json')}
            for unit in bundle.get('case_evidence_units',[]):
                preparation_counts['evidence_units']+=1
                timeline=timelines[unit['case_id']]
                dates={datetime.fromisoformat(event['occurred_at']).date()
                       for event in unit['events'] if event['relative_hours']>0}
                clauses=[{'id':f'C{index:03d}','text':part} for index,part in enumerate(
                    dict.fromkeys(text.strip() for text in re.split(r'[。；\n]+',unit['text']) if text.strip()),1)]
                docs=[]; bindings={}
                for date in sorted(dates):
                    key=(timeline['patient_id'],date)
                    cursor.execute('SELECT source_info_ids FROM icu_daily_archive WHERE patient_id=%s AND archive_date=%s',key)
                    pointers={str(value) for archive in cursor.fetchall()
                              for value in json.loads(archive['source_info_ids'] or '[]')}
                    cursor.execute('SELECT info_id,'+','.join(fields)+' FROM patient_info WHERE patient_id=%s AND date=%s ORDER BY info_id',key)
                    for raw in cursor.fetchall():
                        if str(raw['info_id']) not in pointers:
                            continue
                        for field in fields:
                            text=raw[field]
                            if not text or not text.strip():
                                continue
                            identifier=f'R{len(docs)+1:03d}'
                            docs.append({'id':identifier,'date':str(date),'field':field,'text':text})
                            bindings[identifier]={'record_id':raw['info_id'],'field':field,'field_sha256':digest(text)}
                items.append({'trace':trace.name,'unit_id':unit['id'],'claim_sha256':digest(unit['text']),
                              'request':{'clauses':clauses,'original_documents':docs},'bindings':bindings})
        db.rollback()
    return items

def validate(request, response, bindings):
    expected={row['id'] for row in request['clauses']}
    docs={row['id']:row['text'] for row in request['original_documents']}
    outputs=response.get('clauses')
    if not isinstance(outputs,list) or any(not isinstance(row,dict) for row in outputs):
        raise ValueError('invalid_clause_array')
    ids=[row.get('id') for row in outputs]
    if len(ids)!=len(expected) or set(ids)!=expected:
        raise ValueError('incomplete_clause_matrix')
    results=[]
    for row in outputs:
        verdict=row.get('verdict'); citations=row.get('citations')
        if verdict not in {'SUPPORTED','PARTIAL','CONTRADICTED','NOT_FOUND'} or not isinstance(citations,list):
            raise ValueError('invalid_verdict')
        if bool(citations)!=(verdict!='NOT_FOUND'):
            raise ValueError('missing_or_unexpected_citations')
        positions=[]
        for ref in citations:
            if not isinstance(ref,dict):raise ValueError('invalid_citation')
            document_id=ref.get('document_id');quote=ref.get('quote')
            if document_id not in docs or not isinstance(quote,str) or len(quote.strip())<4:
                raise ValueError('unbound_citation')
            start=docs[document_id].find(quote)
            if start<0:raise ValueError('nonliteral_citation')
            positions.append({**bindings[document_id],'start':start,'end':start+len(quote)})
        results.append({'clause_id':row['id'],'verdict':verdict,'original_positions':positions})
    return results

async def main():
    items=prepare()
    statuses=Counter();clause_verdicts=Counter()
    for number,item in enumerate(items,1):
        request=item['request']
        encoded=json.dumps(request,ensure_ascii=False)
        result={'sample':number,'clauses':len(request['clauses']),'documents':len(request['original_documents']),
                'request_chars':len(encoded)}
        private={**item,'request_sha256':digest(encoded)}
        if globals().get('PREPARE_ONLY',False):
            result['status']='SOURCE_PREPARED_NOT_REVIEWED'
        elif not request['original_documents']:
            result['status']='NO_BOUND_SAME_DAY_ORIGINAL'
        elif len(encoded)>24000:
            result['status']='FULL_ORIGINAL_INPUT_OVER_BUDGET'
        else:
            try:
                async with asyncio.timeout(75):
                    proposed,model=await providers.chat(PROMPT,encoded,'verify')
                private.update(raw_model_output=proposed,model=model)
                reviewed=validate(request,proposed,item['bindings'])
                private['validated_clauses']=reviewed
                counts=Counter(value['verdict'] for value in reviewed)
                clause_verdicts.update(counts)
                result['verdicts']=dict(counts)
                result['status']='MODEL_SUPPORT_ALL' if counts['SUPPORTED']==len(reviewed) else 'MODEL_SUPPORT_INCOMPLETE'
            except Exception as exc:
                result.update(status='REVIEW_FAILED',type=type(exc).__name__)
        private['result']=result
        with (root/f'U{number:03d}.private.json').open('x') as stream:
            json.dump(private,stream,ensure_ascii=False,indent=2)
        statuses[result['status']]+=1
        print(json.dumps(result),flush=True)
    report={'status':'FINISHED','units':len(items),'unit_statuses':dict(statuses),
            'clause_verdicts':dict(clause_verdicts),
            'preparation_counts':dict(preparation_counts),
            'scope':('frozen same-day originals prepared; no semantic review yet' if globals().get('PREPARE_ONLY',False)
                else 'automated original-note semantic review with literal cited spans; no clinical acceptance or time availability proof')}
    with (root/'summary.json').open('x') as stream:
        json.dump(report,stream,indent=2)
    print(json.dumps(report),flush=True)

asyncio.run(main())
