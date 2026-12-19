"""Replay real indexed states through the live answer API, keeping records server-side."""
import json
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

import pymysql

sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
from clinical_matcher.config import Settings
s=Settings.load(Path('/data/clinical-trajectory-matcher'))
base='http://127.0.0.1:8776/case-experience/v1'
opener=build_opener(ProxyHandler({}))


def call(path, body=None, timeout=20):
    req=Request(base+path,None if body is None else json.dumps(body).encode(),
                {'Content-Type':'application/json'})
    with opener.open(req,timeout=timeout) as response:
        return json.load(response)


with pymysql.connect(host=s.state_db_host,port=s.state_db_port,user=s.state_db_user,
    password=s.state_db_password,database=s.state_db_name,connect_timeout=8,read_timeout=25) as db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION READ ONLY')
    cursor.execute("""SELECT r.payload,e.payload FROM records r JOIN extracts e ON e.record_key=r.record_key
        AND e.content_hash=r.content_hash AND e.configuration=%s
        WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source'))=%s
            AND JSON_LENGTH(JSON_EXTRACT(e.payload,'$.facts')) >= 8
        ORDER BY SHA2(CONCAT('full-replay-20261111:',r.record_key),256) LIMIT 80""",
        (s.fingerprint(),s.active_sources()[0]))
    candidates=[(json.loads(row[0]),json.loads(row[1])) for row in cursor.fetchall()]
    db.rollback()

seen=set()
contexts_examined=0
for candidate,extraction in candidates:
    clinical=[fact for fact in extraction['facts'] if fact.get('kind') in ('diagnosis','symptom','organ_state')
              and fact.get('role')=='current' and fact.get('polarity')!='absent']
    if not clinical:
        continue
    patient=candidate['patient_id']
    if patient in seen:
        continue
    anchor=candidate['archive_date']+'T00:00:00+08:00'
    try:
        request=call('/context/'+quote(patient,safe='')+'?'+urlencode({'anchor_time':anchor}))
        contexts_examined+=1
        context=request['current_patient_key_context']
        visible='\n'.join([context.get('patient_summary',''),context.get('recent_course',''),
                           *context.get('current_treatments',[])])
        if not any(fact['evidence']['quote'] in visible for fact in clinical):
            continue
        seen.add(patient)
        index=len(seen)
        request.update(doctor_question='参考相似历史病例，分析这一时点之后值得关注的病程分支与风险信号。',
            timeout_ms=115000,use_case=True)
        result=call('/answer',request,timeout=245)
        experience=result.get('experience',{})
        diag=experience.get('diagnostics',{})
        keys=('matcher_recalled_count','recalled_count','candidate_count','comparable_count',
              'with_followup_count','comparable_count_by_topic','unknown_count_by_topic')
        output={'sample':index,'status':result.get('status'),'has_answer':bool(result.get('answer')),
            'experience_status':experience.get('status'),'experience_used':experience.get('case_useful'),
            'fixed_knowledge_status':result.get('fixed_knowledge_status'),
            'counts':{key:diag[key] for key in keys if key in diag},
            'trace_id':result.get('trace_id'),'reason':experience.get('reason','')}
    except HTTPError as exc:
        if patient not in seen:
            continue
        output={'sample':index,'status':'HTTP_ERROR','code':exc.code}
    except Exception as exc:
        if patient not in seen:
            continue
        output={'sample':index,'status':'ERROR','type':type(exc).__name__}
    # Topic names are model output based on real data, so keep detailed diagnostics
    # in the private server log. Public status omits their text.
    print(json.dumps(output,ensure_ascii=False),flush=True)
    if index>=3:
        break
print(json.dumps({'status':'FINISHED','samples':len(seen),'contexts_examined':contexts_examined}),flush=True)
