"""Exercise concurrent real-model answers and verify per-request trace isolation."""
import asyncio
from datetime import datetime,timezone
import json
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from dotenv import dotenv_values
import httpx

live=Path('/data/case-experience-engine')
config=dotenv_values(live/'.env')
runs=live/(config.get('CE_RUNS_DIR') or 'runs')
base='http://127.0.0.1:8776'
markers=['ISOLATION_'+uuid4().hex for _ in range(3)]


def percentile(values, fraction):
    ordered=sorted(values)
    position=(len(ordered)-1)*fraction
    lower=int(position)
    upper=min(lower+1,len(ordered)-1)
    return ordered[lower]+(ordered[upper]-ordered[lower])*(position-lower)


async def main():
    started=perf_counter()
    async with httpx.AsyncClient(trust_env=False,follow_redirects=False,timeout=150) as client:
        gate=asyncio.Event()
        async def answer(index):
            marker=markers[index]
            request={'request_id':'CONC_'+uuid4().hex,'query_patient_id':'SYNTHETIC_'+uuid4().hex,
                'query_anchor_time':datetime.now(timezone.utc).isoformat(),
                'doctor_question':'这是工程隔离测试，请仅复述本请求记录的工程标识，不作医疗推理。',
                'current_patient_key_context':{'patient_summary':'当前工程标识为'+marker},
                'fixed_knowledge':['工程规则：回答只复述当前请求明确记录的标识。'],
                'retrieve_fixed_knowledge':False,'use_case':False}
            await gate.wait()
            begin=perf_counter()
            try:
                response=await client.post(base+'/case-experience/v1/answer',json=request)
                elapsed=(perf_counter()-begin)*1000
                response.raise_for_status()
                result=response.json()
                path=runs/result['trace_id']
                payload=json.loads((path/'10_final_input.json').read_text())
                encoded=json.dumps(payload,ensure_ascii=False)
                trace_isolated=marker in encoded and all(other not in encoded for other in markers if other!=marker)
                text=result.get('answer') or ''
                answer_isolated=marker in text and all(other not in text for other in markers if other!=marker)
                return {'sample':index,'http':response.status_code,'status':result['status'],
                    'elapsed_ms':round(elapsed,3),'trace_id':result['trace_id'],
                    'trace_isolated':trace_isolated,'answer_isolated':answer_isolated,
                    'case_used':result.get('experience',{}).get('case_useful'),
                    'fixed_status':result.get('fixed_knowledge_status')}
            except Exception as exc:
                return {'sample':index,'status':'EXECUTION_ERROR','error_type':type(exc).__name__,
                    'elapsed_ms':round((perf_counter()-begin)*1000,3)}
        tasks=[asyncio.create_task(answer(index)) for index in range(len(markers))]
        gate.set()
        await asyncio.sleep(.5)
        probe_start=perf_counter()
        health=await asyncio.gather(*(client.get(base+'/healthz') for _ in range(5)),return_exceptions=True)
        health_ok=sum(isinstance(item,httpx.Response) and item.status_code==200 for item in health)
        health_ms=(perf_counter()-probe_start)*1000
        results=await asyncio.gather(*tasks)
    elapsed=perf_counter()-started
    latencies=[row['elapsed_ms'] for row in results]
    return {'scope':'three simultaneous case-disabled real-model synthetic requests',
        'requests':len(results),'duration_seconds':round(elapsed,3),
        'completed_per_second':round(sum(row.get('status')=='READY' for row in results)/elapsed,4),
        'p50_ms':round(percentile(latencies,.5),3),'p95_ms':round(percentile(latencies,.95),3),
        'health_probes':{'successes':health_ok,'total':5,'combined_elapsed_ms':round(health_ms,3)},
        'results':results}

print(json.dumps(asyncio.run(main()),indent=2),flush=True)
