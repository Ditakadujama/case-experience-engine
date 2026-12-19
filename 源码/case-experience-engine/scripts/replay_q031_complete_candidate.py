"""Run Q031 through all current case stages with its frozen original knowledge snapshot."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys

import httpx
sys.path.insert(0,STAGE+'/src')
from case_experience.app import create_app
from case_experience.config import Settings
from case_experience.models import AnswerRequest
from case_experience.run_manifest import export_run_manifest

root=Path(__file__).resolve().parent
os.umask(0o077)
os.chdir('/data/case-experience-engine')
original=next(Path('/data/.ce-remediation-20261111/frozen-cohort-replay-v6/traces').glob('FROZEN_V6_Q031_*'))
raw=json.loads((original/'00_question.json').read_text())
raw.update(request_id='Q031_COMPLETE_CANDIDATE',use_case=True,timeout_ms=300000,plan_token=None)
fixed=json.loads((original/'fixed_knowledge_status.json').read_text())
settings=Settings.load().model_copy(update={'runs_dir':root/'traces','max_timeout_ms':300000})

async def main():
    app=create_app(settings)
    engine=app.state.engine
    resolve=engine.resolve_fixed_knowledge
    async def frozen_fixed(req,trace):
        trace.fixed_knowledge_result=fixed
        return await resolve(req,trace)
    engine.resolve_fixed_knowledge=frozen_fixed
    async with app.router.lifespan_context(app),httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1',trust_env=False) as client:
        async with asyncio.timeout(480):
            response=await client.post('/case-experience/v1/answer',json=AnswerRequest.model_validate(raw).model_dump(mode='json'))
        response.raise_for_status()
        output=response.json()
    path=settings.runs_dir/output['trace_id']
    final=json.loads((path/'10_final_input.json').read_text())
    effective=json.loads((path/'00_question.json').read_text())
    assert final['CURRENT_PATIENT']==effective['current_patient_key_context']
    assert final['FIXED_KNOWLEDGE']==fixed['knowledge']
    experience=output['experience']
    result={'status':'FINISHED','answer_status':output['status'],'has_answer':bool(output.get('answer')),
        'experience_status':experience['status'],'case_used':experience['case_useful'],
        'case_in_final_input':'CASE_EXPERIENCE' in final,
        'current_context_exact':True,'fixed_knowledge_exact':True,
        'original_request_sha256':hashlib.sha256((original/'00_question.json').read_bytes()).hexdigest(),
        'candidate_stage':STAGE,'scope':'all case stages through normal answer API; original context and frozen knowledge snapshot'}
    guard=path/'12_guard_after_correction.json'
    if not guard.is_file():guard=path/'12_guard.json'
    if guard.is_file():result['final_guard_flags']=json.loads(guard.read_text())
    result['counts']={key:value for key,value in experience.get('diagnostics',{}).items() if type(value) in (int,float)}
    export_run_manifest(path,settings,source_root=Path(STAGE))
    (root/'summary.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result),flush=True)

asyncio.run(main())
