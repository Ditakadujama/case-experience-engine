"""Build only the existing matcher through its owning HTTP service; resumable jobs."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import httpx
import run_patient20_pilot as base

OUT=base.ROOT/'data/experiments/eligible20_20261011'

async def run(target):
    os.umask(0o077)
    plan=base.read(OUT/'selection_plan.private.json')
    candidates=plan['expansion_candidates']
    async with httpx.AsyncClient(base_url='http://127.0.0.1:8765',timeout=60,trust_env=False) as http:
        for start in range(0,len(candidates),10):
            checkpoint=OUT/'expansion'/f'batch_{start:04d}.json'
            ids=[r['case_key'] for r in candidates[start:start+10]]
            if checkpoint.exists():
                job=base.read(checkpoint)
                if job.get('status')=='completed':continue
            else:
                coverage=(await http.get('/api/experience-status')).json()
                print('COVERAGE',json.dumps(coverage),flush=True)
                if coverage['cases_with_facts']>=target:
                    base.save(OUT/'expansion'/f'coverage_target_{target}.json',coverage);return
                response=await http.post('/api/build',json={'case_ids':ids});response.raise_for_status()
                job=response.json();base.save(checkpoint,{**job,'case_ids':ids})
                print('BUILD_SUBMITTED',start,job['job_id'] if 'job_id' in job else job['id'],flush=True)
            job_id=job.get('job_id') or job['id']
            last=None
            while True:
                response=await http.get('/api/jobs/'+job_id);response.raise_for_status();state=response.json()
                base.save(checkpoint,{**state,'job_id':job_id,'case_ids':ids})
                if state['status'] in ('failed','interrupted'):
                    print('BUILD_TERMINAL_FAILURE',json.dumps(state,ensure_ascii=False),flush=True)
                    raise RuntimeError('EXISTING_JOB_FAILED_REQUIRES_INSPECTION')
                if state['status']=='completed':
                    print('BUILD_COMPLETED',start,json.dumps(state.get('payload'),ensure_ascii=False),flush=True);break
                marker=(state['status'],state['message'])
                if marker!=last:print('BUILD_PROGRESS',start,state['message'],flush=True);last=marker
                await asyncio.sleep(45)
        raise RuntimeError('EXPANSION_RESERVES_EXHAUSTED_BEFORE_TARGET')

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--target',type=int,choices=[800,1000],default=800)
    asyncio.run(run(parser.parse_args().target))
