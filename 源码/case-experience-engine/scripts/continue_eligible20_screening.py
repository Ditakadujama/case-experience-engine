"""Wait for the sole 800-case bank, then screen fixed candidates; no predictions."""
import asyncio
import json
import os
import httpx
import run_patient20_pilot as base
import run_eligible20_experiment as experiment

async def main():
    os.umask(0o077)
    out=experiment.OUT
    async with httpx.AsyncClient(base_url='http://127.0.0.1:8765',timeout=60,trust_env=False) as http:
        last=None
        while not (out/'expansion/coverage_target_800.json').exists():
            files=sorted((out/'expansion').glob('batch_*.json'))
            if files:
                state=base.read(files[-1]);job_id=state['job_id']
                r=await http.get('/api/jobs/'+job_id);r.raise_for_status();live=r.json()
                marker=(job_id,live['status'],live['message'])
                if marker!=last:print('WAIT_LIVE_EXPANSION',json.dumps(marker,ensure_ascii=False),flush=True);last=marker
                if live['status'] in ('failed','interrupted'):
                    raise RuntimeError('EXPANSION_JOB_TERMINAL_FAILURE')
            await asyncio.sleep(45)
    # A single source-only worker owns initial labels. Wait before reading any
    # pending label so screening cannot duplicate calls or overwrite evidence.
    source_phase=out/'evaluator_only/annotation_preflight.freeze.json'
    if source_phase.exists():
        while not (out/'evaluator_only/annotation_initial_completed.json').exists():
            execution=base.read(out/'evaluator_only/annotation_execution.json')
            try:os.kill(execution['pid'],0)
            except ProcessLookupError:raise RuntimeError('SOURCE_ANNOTATION_WORKER_STOPPED_BEFORE_COMPLETION')
            print('WAIT_LIVE_SOURCE_ANNOTATION',execution.get('last_study_id'),flush=True)
            await asyncio.sleep(45)
    plan=base.read(out/'selection_plan.private.json')
    await experiment.screen(800,len(plan['candidates']))
    if not (out/'bank_800/selection_ready_for_source_audit.json').exists():
        raise RuntimeError('EXHAUSTED_FIXED_CANDIDATES_WITHOUT_20_STRICT_PACKS')

if __name__=='__main__':asyncio.run(main())
