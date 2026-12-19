"""Three real contexts through concurrent case-enabled answers on an isolated candidate."""
import asyncio
import json
import os
from pathlib import Path
import sys
from time import perf_counter

import httpx

root = Path(__file__).resolve().parent
os.umask(0o077)
os.chdir('/data/case-experience-engine')
sys.path.insert(0, STAGE+'/src')
from case_experience.app import create_app
from case_experience.config import Settings
from case_experience.models import AnswerRequest

frozen = Path('/data/.ce-remediation-20261111/frozen-cohort-replay-v6')
samples = ('Q001', 'Q002', 'Q003')
inputs = [json.loads((frozen/(sample+'.request.private.json')).read_text()) for sample in samples]
patients = [request['query_patient_id'] for request in inputs]
assert len(set(patients)) == 3
settings = Settings.load().model_copy(update={'runs_dir':root/'traces'})
for sample, request in zip(samples, inputs):
    request.update(request_id='REAL_CONCURRENCY_'+sample,use_case=True,
        experience_recall_mode='broad',retrieve_fixed_knowledge=False,fixed_knowledge=[],
        excluded_patient_ids=sorted(set(patients)|set(request.get('excluded_patient_ids',[]))),
        timeout_ms=min(120000, settings.max_timeout_ms))
    AnswerRequest.model_validate(request)
    (root/(sample+'.request.private.json')).write_text(json.dumps(request,ensure_ascii=False))

def percentile(values,fraction):
    ordered=sorted(values)
    position=(len(ordered)-1)*fraction
    lower=int(position)
    upper=min(lower+1,len(ordered)-1)
    return round(ordered[lower]+(ordered[upper]-ordered[lower])*(position-lower),2)

async def main():
    app=create_app(settings)
    started=perf_counter()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1',trust_env=False) as client:
        gate=asyncio.Event()
        async def answer(sample,request):
            await gate.wait()
            start=perf_counter()
            row={'sample':sample}
            try:
                async with asyncio.timeout(280):
                    response=await client.post('/case-experience/v1/answer',json=request)
                row['http']=response.status_code
                response.raise_for_status()
                result=response.json()
                trace=settings.runs_dir/result['trace_id']
                saved=json.loads((trace/'00_original_question.json').read_text())
                effective=json.loads((trace/'00_question.json').read_text())
                final=json.loads((trace/'10_final_input.json').read_text())
                experience=result['experience']
                provenance=experience.get('provenance',{})
                exclusions=set(request['excluded_patient_ids'])
                historical_ids=set(provenance.get('case_ids',[]))
                row.update(status=result['status'],experience_status=experience['status'],
                    has_answer=bool(result.get('answer')),case_supplied_to_final='CASE_EXPERIENCE' in final,
                    cited_history_patients=len(historical_ids),historical_exclusions_respected=not historical_ids&exclusions,
                    request_identity_preserved=saved['request_id']==effective['request_id']==result['request_id']==request['request_id']
                        and saved['query_patient_id']==effective['query_patient_id']==request['query_patient_id'],
                    final_current_context_exact=final['CURRENT_PATIENT']==effective['current_patient_key_context'],
                    final_anchor_exact=final['QUERY_ANCHOR_TIME']==effective['query_anchor_time'],
                    fixed_status=result.get('fixed_knowledge_status'))
            except Exception as exc:
                row.update(status='EXECUTION_ERROR',error_type=type(exc).__name__)
            row['elapsed_ms']=round((perf_counter()-start)*1000,2)
            (root/(sample+'.result.json')).write_text(json.dumps(row,indent=2))
            print(json.dumps(row),flush=True)
            return row
        tasks=[asyncio.create_task(answer(sample,request)) for sample,request in zip(samples,inputs)]
        gate.set()
        await asyncio.sleep(.5)
        health=await asyncio.gather(*(client.get('/healthz') for _ in range(5)),return_exceptions=True)
        results=await asyncio.gather(*tasks)
    elapsed=perf_counter()-started
    times=[result['elapsed_ms'] for result in results]
    report={'status':'FINISHED','scope':'three concurrent case-enabled real contexts, broad mode, no knowledge retrieval',
        'candidate_stage':STAGE,'results':results,'p50_ms':percentile(times,.5),'p95_ms':percentile(times,.95),
        'ready_per_second':round(sum(result['status']=='READY' for result in results)/elapsed,4),
        'health_successes':sum(isinstance(item,httpx.Response) and item.status_code==200 for item in health),
        'health_probes':len(health),'duration_seconds':round(elapsed,2),
        'clinical_comparability':'UNCONFIRMED'}
    (root/'summary.json').write_text(json.dumps(report,indent=2))
    print(json.dumps(report),flush=True)

asyncio.run(main())
