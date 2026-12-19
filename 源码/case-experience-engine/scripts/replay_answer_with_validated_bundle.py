"""Continue Q031 from its checked aggregation checkpoint through the real answer API."""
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
from case_experience.models import AnswerRequest,BuildResponse,Bundle
from case_experience.summary_source import LIMITATIONS
from case_experience.run_manifest import export_run_manifest

root=Path(__file__).resolve().parent
os.umask(0o077)
os.chdir('/data/case-experience-engine')
original=next(Path('/data/.ce-remediation-20261111/frozen-cohort-replay-v6/traces').glob('FROZEN_V6_Q031_*'))
aggregate=Path('/data/.ce-remediation-20261111/saved-aggregation-contract-v1')
assert json.loads((aggregate/'summary.json').read_text())['bundle_guard_passed'] is True
checked=next((aggregate/'traces').glob('Q031_AGGREGATION_CONTRACT_*'))
bundle_path=checked/'validated_bundle.json'
bundle=Bundle.model_validate_json(bundle_path.read_text())
bundle.limitations=list(dict.fromkeys([*bundle.limitations,*LIMITATIONS]))
request=json.loads((original/'00_question.json').read_text())
request.update(request_id='Q031_FROZEN_BUNDLE_ANSWER',use_case=True)
fixed=json.loads((original/'fixed_knowledge_status.json').read_text())
settings=Settings.load().model_copy(update={'runs_dir':root/'traces','max_timeout_ms':300000})
assert len(bundle.model_dump_json())<=settings.max_bundle_chars

async def main():
    app=create_app(settings)
    engine=app.state.engine
    resolve=engine.resolve_fixed_knowledge
    async def frozen_fixed(req,trace):
        trace.fixed_knowledge_result=fixed
        return await resolve(req,trace)
    engine.resolve_fixed_knowledge=frozen_fixed
    async def frozen_build(req,trace,prepared_plan=None):
        assert req.query_patient_id==request['query_patient_id']
        assert req.current_patient_key_context.model_dump(mode='json')==request['current_patient_key_context']
        trace.save('08_case_experience_bundle',bundle)
        trace.save('resumed_checkpoint',{'aggregate_source_sha256':hashlib.sha256(bundle_path.read_bytes()).hexdigest(),
            'mode':'validated saved bundle; no retrieval/planning/applicability rerun'})
        case_ids=sorted({unit['case_id'] for unit in bundle.case_evidence_units})
        return BuildResponse(request_id=req.request_id,trace_id=trace.trace_id,status='READY',case_useful=True,
            case_experience_bundle=bundle,mode=settings.mode,provenance={'case_ids':case_ids,
                'analysis_scope':req.analysis_scope,'data_source':settings.public()['source_name'],
                'checkpoint_replay':True})
    engine._build=frozen_build
    async with app.router.lifespan_context(app),httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1',trust_env=False) as client:
        response=await client.post('/case-experience/v1/answer',json=AnswerRequest.model_validate(request).model_dump(mode='json'))
        response.raise_for_status()
        output=response.json()
    trace=settings.runs_dir/output['trace_id']
    final=json.loads((trace/'10_final_input.json').read_text())
    effective=json.loads((trace/'00_question.json').read_text())
    assert final['CURRENT_PATIENT']==effective['current_patient_key_context']
    assert final['FIXED_KNOWLEDGE']==fixed['knowledge']
    assert final['CASE_EXPERIENCE']==bundle.model_dump(mode='json')
    result={'status':'FINISHED','answer_status':output['status'],'has_answer':bool(output.get('answer')),
        'experience_status':output['experience']['status'],'case_in_final_input':True,
        'case_patients':len(output['experience']['provenance']['case_ids']),
        'evidence_units':len(bundle.case_evidence_units),'corrected':output.get('corrected'),
        'current_context_exact':True,'fixed_knowledge_exact':True,'scope':'frozen validated bundle to normal answer API; real reasoner and final guard'}
    guard_path=trace/'12_guard_after_correction.json'
    if not guard_path.is_file():guard_path=trace/'12_guard.json'
    if guard_path.is_file():result['final_guard_flags']=json.loads(guard_path.read_text())
    export_run_manifest(trace,settings,source_root=Path(STAGE))
    (root/'summary.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result),flush=True)

asyncio.run(main())
