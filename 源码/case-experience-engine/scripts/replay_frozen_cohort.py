"""Replay all fifty frozen engineering queries with source checks and durable checkpoints."""
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
from urllib.parse import quote,urlencode

import httpx
import pymysql

directory=Path(__file__).parent
revision=globals().get('REVISION',3)
sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from clinical_matcher.config import Settings as MatcherSettings

frozen_path=Path(globals().get('FROZEN_PATH','/data/.ce-remediation-20261111/frozen-recall-ablation/cohort.private.json'))
cohort=json.loads(frozen_path.read_text())
cohort_hash=hashlib.sha256(frozen_path.read_bytes()).hexdigest()
s=MatcherSettings.load(Path('/data/clinical-trajectory-matcher'))
cases={}
query_ids=sorted({item['query_case'] for item in cohort['queries']})
# Only identity and version references are needed here. Loading every raw daily
# source and all extracted facts duplicates the live matcher's multi-GB state.
with pymysql.connect(host=s.state_db_host,port=s.state_db_port,user=s.state_db_user,
        password=s.state_db_password,database=s.state_db_name,connect_timeout=8,
        read_timeout=30,cursorclass=pymysql.cursors.DictCursor) as db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    slots=','.join(['%s']*len(query_ids))
    cursor.execute('SELECT r.case_key,r.record_key,r.content_hash,COALESCE(p.patient_id,r.patient_key) patient_id '
        'FROM records r LEFT JOIN patient_labels p ON p.patient_key=r.patient_key '
        'WHERE r.case_key IN ('+slots+') ORDER BY r.case_key,r.record_key',query_ids)
    for row in cursor:
        case=cases.setdefault(row['case_key'],{'patient_id':row['patient_id'],'records':[]})
        case['records'].append({'record_key':row['record_key'],'content_hash':row['content_hash']})
    db.rollback()
sys.path.insert(0,STAGE+'/src')
spec=importlib.util.spec_from_file_location('case_experience.summary_source',SUMMARY_SOURCE)
module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
from case_experience.app import create_app
from case_experience.config import Settings
import case_experience.provider as provider
prompts=directory/'prompts'
shutil.copytree(provider.PROMPT_ROOT,prompts)
(prompts/'planner.txt').write_text(PLANNER)
provider.PROMPT_ROOT=prompts
os.chdir('/data/case-experience-engine')
settings=Settings.load().model_copy(update={'max_timeout_ms':300000,'runs_dir':directory/'traces'})
settings.public()
(directory/'protocol.json').write_text(json.dumps({'cohort_sha256':cohort_hash,'queries':len(cohort['queries']),
    'selection':'all fifty frozen queries, no success-based stopping','build_budget_ms':300000,
    'clinical_thresholds_changed':False,'mode':'isolated candidate, normal context API',
    'candidate_stage':STAGE, 'revision':revision, 'supersedes':globals().get('SUPERSEDES'),
    'revision_reason':globals().get('REVISION_REASON'),
    'context_provider':'same isolated candidate normal context API',
    'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    'query_snapshot_loading':'selected query identity/version columns only; no whole-cohort source text'},indent=2))

async def main():
    app=create_app(settings)
    async with app.router.lifespan_context(app),httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1',trust_env=False) as candidate:
        for item in cohort['queries']:
            sample=item['sample'];case=cases.get(item['query_case']);phase='source_check'
            result_file=directory/(sample+'.result.json')
            if not case:
                output={'sample':sample,'status':'SOURCE_CASE_MISSING'}
            else:
                expected=cohort['source_cases'][item['query_case']]
                current=[(row['record_key'],row['content_hash']) for row in case['records']]
                if sorted(map(tuple,expected))!=sorted(current):
                    output={'sample':sample,'status':'SOURCE_VERSION_CHANGED'}
                else:
                    try:
                        query=quote(case['patient_id'],safe='')
                        anchor=item['anchor_date']+'T00:00:00+08:00'
                        phase='context'
                        response=await candidate.get('/case-experience/v1/context/'+query+'?'+urlencode({'anchor_time':anchor}))
                        response.raise_for_status()
                        request=response.json()
                        request.update(request_id='FROZEN_V'+str(revision)+'_'+sample+'_20261111',timeout_ms=300000,use_case=True,
                            doctor_question='围绕当前记录的“'+'、'.join(item['focus'])+'”，参考相似历史病例说明后续病程分支和重要差异。')
                        checkpoint=directory/(sample+'.request.private.json')
                        checkpoint.write_text(json.dumps(request,ensure_ascii=False,indent=2));checkpoint.chmod(0o600)
                        # ASGI call runs in this durable process. An error is retained
                        # as a failed query, and is never resubmitted automatically.
                        phase='answer'
                        async with asyncio.timeout(440):
                            response=await candidate.post('/case-experience/v1/answer',json=request)
                        response.raise_for_status()
                        result=response.json();experience=result.get('experience',{})
                        output={'sample':sample,'status':result['status'],'experience_status':experience.get('status'),
                            'experience_used':experience.get('case_useful'),'has_answer':bool(result.get('answer')),
                            'trace_id':result.get('trace_id'),
                            'counts':{key:value for key,value in experience.get('diagnostics',{}).items()
                                      if isinstance(value,(int,float))}}
                    except Exception as exc:
                        output={'sample':sample,'status':'EXECUTION_ERROR','type':type(exc).__name__,
                            'failure_phase':phase}
                        if isinstance(exc,httpx.HTTPStatusError):
                            output['http_status']=exc.response.status_code
            result_file.write_text(json.dumps(output,indent=2));result_file.chmod(0o600)
            print(json.dumps(output),flush=True)
    print(json.dumps({'status':'FINISHED','queries':len(cohort['queries']),'cohort_sha256':cohort_hash}),flush=True)

asyncio.run(main())
