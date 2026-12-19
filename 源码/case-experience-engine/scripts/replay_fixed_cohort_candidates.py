"""Replay all 50 fixed requests through both candidate APIs and real models.

The matcher query app does not enter its startup lifespan: that hook interrupts
shared-store jobs and belongs to the sole live service. Query handlers, source
checks and thresholds are unchanged. asyncio.run closes this process's tasks.
"""
import asyncio
from collections import Counter
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,MATCHER_STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
sys.path.insert(0,STAGE+'/src')
import httpx
from clinical_matcher.app import create_app as create_matcher
from clinical_matcher.config import Settings as MatcherSettings
from case_experience.app import create_app
from case_experience.adapters import MatcherClient
from case_experience.config import Settings
from case_experience.run_manifest import export_run_manifest

root=Path(globals().get('OUTPUT_ROOT',Path(__file__).resolve().parent))
attempt=int(globals().get('ATTEMPT',0))
revision=int(globals().get('REVISION',7))
os.umask(0o077)
os.chdir('/data/case-experience-engine')
cohort_path=Path('/data/.ce-remediation-20261111/frozen-recall-ablation-v2/cohort.private.json')
cohort=json.loads(cohort_path.read_text())
cohort_count=len(cohort['queries'])
selected_samples=globals().get('SELECTED_SAMPLES')
if selected_samples is not None:
    assert len(selected_samples)==len(set(selected_samples)) and selected_samples
    assert set(selected_samples)<={row['sample'] for row in cohort['queries']}
    cohort={**cohort,'queries':[row for row in cohort['queries'] if row['sample'] in selected_samples]}
original_root=Path('/data/.ce-remediation-20261111/frozen-cohort-replay-v6')
settings=Settings.load().model_copy(update={'runs_dir':root/'traces','max_timeout_ms':300000})
matcher_settings=MatcherSettings.load(Path('/data/clinical-trajectory-matcher'))
snapshot_path=globals().get('VECTOR_SNAPSHOT')
if snapshot_path:
    vector_manifest=Path(snapshot_path).parent/'summary.json'
    assert json.loads(vector_manifest.read_text())['status']=='FINISHED'
    matcher_settings=replace(matcher_settings,qdrant_path=Path(snapshot_path),qdrant_url='')
protocol={'queries':len(cohort['queries']),'cohort_sha256':hashlib.sha256(cohort_path.read_bytes()).hexdigest(),
    'full_cohort_queries':cohort_count,'selected_samples':selected_samples,
    'experience_stage':STAGE,'matcher_stage':MATCHER_STAGE,'prompt_version':settings.public()['prompt_version'],
    'request_source':'all original V6 requests; only request identifier and timeout changed',
    'knowledge':'original per-query frozen knowledge/status; no knowledge retrieval',
    'clinical_thresholds_changed':False,'success_based_stopping':False,
    'matcher_transport':'actual candidate API via ASGI; startup stale-job interruption omitted',
    'revision':revision,'supersedes':globals().get('SUPERSEDES'),
    'vector_snapshot_manifest_sha256':hashlib.sha256(vector_manifest.read_bytes()).hexdigest() if snapshot_path else None,
    'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
protocol['resume_attempt']=attempt
protocol_path=root/('protocol.json' if not attempt else f'resume_protocol_{attempt}.json')
with protocol_path.open('x') as stream:json.dump(protocol,stream,indent=2)

async def main():
    counts=Counter();experience_counts=Counter();completed=0
    matcher=create_matcher(matcher_settings)
    app=create_app(settings)
    snapshots={}
    engine=app.state.engine
    resolve=engine.resolve_fixed_knowledge
    async def frozen_fixed(req,trace):
        trace.fixed_knowledge_result=snapshots[req.request_id]
        return await resolve(req,trace)
    engine.resolve_fixed_knowledge=frozen_fixed
    async with app.router.lifespan_context(app),httpx.AsyncClient(
        transport=httpx.ASGITransport(app=matcher),base_url='http://127.0.0.1',trust_env=False,
        timeout=settings.http_timeout_seconds) as matcher_client,httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1',trust_env=False) as client:
        engine.retriever.matcher=MatcherClient(settings,matcher_client)
        for query in cohort['queries']:
            sample=query['sample'];phase='frozen_input'
            checkpoint=root/(sample+'.result.json')
            if checkpoint.is_file():
                previous=json.loads(checkpoint.read_text())
                assert previous['sample']==sample
                completed+=1;counts[previous['status']]+=1
                experience_counts[previous.get('experience_status','NOT_REACHED')]+=1
                print(json.dumps({'event':'CHECKPOINT_REUSED','sample':sample}),flush=True)
                continue
            result={'sample':sample,'status':'EXECUTION_ERROR'}
            try:
                originals=list((original_root/'traces').glob('FROZEN_V6_'+sample+'_*'))
                assert len(originals)==1
                original=originals[0]
                request=json.loads((original/'00_original_question.json').read_text())
                fixed=json.loads((original/'fixed_knowledge_status.json').read_text())
                request.update(request_id=f'FROZEN_V{revision}_'+sample+'_20261112'+(f'_R{attempt}' if attempt else ''),
                               timeout_ms=300000,use_case=True)
                snapshots[request['request_id']]=fixed
                request_path=root/(sample+(f'.R{attempt}' if attempt else '')+'.request.private.json')
                with request_path.open('x') as stream:json.dump(request,stream,ensure_ascii=False,indent=2)
                phase='answer'
                async with asyncio.timeout(480):
                    response=await client.post('/case-experience/v1/answer',json=request)
                response.raise_for_status()
                output=response.json();experience=output['experience']
                trace=root/'traces'/output['trace_id']
                phase='output_checks'
                effective=json.loads((trace/'00_question.json').read_text())
                assert effective['query_patient_id']==request['query_patient_id']
                assert effective['query_anchor_time']==request['query_anchor_time']
                assert effective['current_patient_key_context']==request['current_patient_key_context']
                final_path=trace/'10_final_input.json'
                if final_path.is_file():
                    final=json.loads(final_path.read_text())
                    assert final['CURRENT_PATIENT']==effective['current_patient_key_context']
                    assert final['FIXED_KNOWLEDGE']==fixed['knowledge']
                export_run_manifest(trace,settings,source_root=Path(STAGE))
                result={'sample':sample,'status':output['status'],'experience_status':experience['status'],
                    'experience_used':experience['case_useful'],'has_answer':bool(output.get('answer')),
                    'trace_id':output['trace_id'],'frozen_inputs_exact':True,
                    'counts':{key:value for key,value in experience.get('diagnostics',{}).items()
                              if type(value) in (int,float)}}
            except Exception as exc:
                result.update(error_type=type(exc).__name__,failure_phase=phase)
            (root/(sample+'.result.json')).write_text(json.dumps(result,indent=2))
            completed+=1;counts[result['status']]+=1
            experience_counts[result.get('experience_status','NOT_REACHED')]+=1
            print(json.dumps(result),flush=True)
    summary={'status':'FINISHED','completed':completed,'expected':len(cohort['queries']),
             'selected_samples':selected_samples,'full_cohort_queries':cohort_count,
             'answer_statuses':dict(counts),'experience_statuses':dict(experience_counts),
             'scope':('preselected subset' if selected_samples else 'fixed whole cohort')+'; both candidate APIs, real models and frozen original knowledge'}
    (root/'summary.json').write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary),flush=True)

try:
    asyncio.run(main())
except Exception as exc:
    result={'status':'FAILED','error_type':type(exc).__name__}
    (root/'summary.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result),flush=True)
