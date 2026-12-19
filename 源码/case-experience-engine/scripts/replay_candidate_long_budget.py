"""Replay the timed-out real request against an isolated candidate application."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
from dotenv import dotenv_values
import httpx

stage=Path(STAGE)
sys.path.insert(0,str(stage/'src'))
spec=importlib.util.spec_from_file_location('case_experience.summary_source',SUMMARY_SOURCE)
module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
from case_experience.app import create_app
from case_experience.config import Settings

live=Path('/data/case-experience-engine');os.chdir(live)
settings=Settings.load()
runs=live/settings.runs_dir
log=Path('/data/.ce-remediation-20261111/problem-confirmed-replay/run.private.log')
row=next(item for line in log.read_text().splitlines() if (item:=json.loads(line)).get('sample')==2)
request=json.loads((runs/row['trace_id']/'00_question.json').read_text())
request.pop('plan_token',None)
request['request_id']='LONG_REPLAY_20261111'
request['timeout_ms']=300000
request['use_case']=True
settings=settings.model_copy(update={'max_timeout_ms':300000,'runs_dir':Path.cwd()/'long-budget-runs'})

async def main():
    app=create_app(settings)
    async with app.router.lifespan_context(app),httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1',trust_env=False) as client:
        response=await client.post('/case-experience/v1/answer',json=request)
        response.raise_for_status()
        result=response.json()
        experience=result.get('experience',{})
        counts=experience.get('diagnostics',{})
        return {'status':result.get('status'),'experience_status':experience.get('status'),
            'experience_used':experience.get('case_useful'),'has_answer':bool(result.get('answer')),
            'counts':{key:value for key,value in counts.items() if isinstance(value,(int,float))},
            'trace_id':result.get('trace_id'),'build_budget_ms':300000,
            'case_thresholds_changed':False}
print(json.dumps(asyncio.run(main())),flush=True)
