"""Verify real shared-index research controls without generating doctor materials.

Uses one frozen query and its existing fixed-knowledge snapshot. Controls are
research inputs, not clinically approved case experience or validated answers.
"""
import asyncio
import hashlib
import json
import os
from dataclasses import replace
from datetime import datetime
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
from case_experience.engine import current_input
from case_experience.evaluation import research_arms,retrieve_controls
from case_experience.models import BuildRequest,BuildResponse,Event
from case_experience.run_manifest import export_run_manifest,write_private
from case_experience.temporal import comparison_time

root=Path(__file__).resolve().parent
os.umask(0o077);os.chdir('/data/case-experience-engine')
original=next((root.parent/'targeted-candidate-replay-v9/traces').glob('FROZEN_V9_Q031_*'))
raw=json.loads((original/'00_question.json').read_text());raw.pop('use_case',None)
fixed=json.loads((original/'09_fixed_knowledge.json').read_text())
raw.update(request_id='RESEARCH_CONTROLS_Q031',fixed_knowledge=fixed,retrieve_fixed_knowledge=False,plan_token=None)
request=BuildRequest.model_validate(raw)
response=BuildResponse.model_validate_json((original/'response.json').read_text())
settings=Settings.load().model_copy(update={'runs_dir':root/'traces'})
snapshot=root.parent/'isolated-vector-snapshot-v1/index'
assert json.loads((snapshot.parent/'summary.json').read_text())['status']=='FINISHED'
matcher_settings=replace(MatcherSettings.load(Path('/data/clinical-trajectory-matcher')),
                         qdrant_path=snapshot,qdrant_url='')
write_private(root/'protocol.json',{'query':'Q031','source_request_sha256':hashlib.sha256((original/'00_question.json').read_bytes()).hexdigest(),
    'fixed_knowledge_sha256':hashlib.sha256((original/'09_fixed_knowledge.json').read_bytes()).hexdigest(),
    'experience_stage':STAGE,'matcher_stage':MATCHER_STAGE,'knowledge_calls':False,
    'clinical_comparability_approved':False,'source':'actual normal matcher API and source-bound research control assembly',
    'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})


async def main():
    app=create_app(settings);engine=app.state.engine
    matcher=create_matcher(matcher_settings)
    assert engine.index is None
    request_effective=engine.source_request(request)
    trace=engine.trace(request_effective)
    async with app.router.lifespan_context(app),httpx.AsyncClient(
            transport=httpx.ASGITransport(app=matcher),base_url='http://127.0.0.1',
            trust_env=False,timeout=settings.http_timeout_seconds) as http:
        engine.retriever.matcher=MatcherClient(settings,http)
        async with asyncio.timeout(420):
            records=await retrieve_controls(engine,request_effective,trace)
    assert records
    keys={record['patient_key'] for record in records}
    assert len(keys)==len(records)
    assert hashlib.sha256(request.query_patient_id.encode()).hexdigest() not in keys
    for record in records:
        anchor=datetime.fromisoformat(record['anchor_time'])
        assert all(comparison_time(Event.model_validate(event))<=anchor for event in record['past'])
        assert all(comparison_time(Event.model_validate(event))>anchor for event in record['future'])
    arms,mapping=research_arms(request_effective,response,original,control_records=records)
    original_context=current_input(request_effective)['CURRENT_PATIENT']
    for arm,payload in arms.items():
        assert payload['CURRENT_PATIENT']==original_context and payload['FIXED_KNOWLEDGE']==fixed
        write_private(root/(arm+'_input.private.json'),payload)
    by_id={record['case_id']:record for record in records}
    assert all(k!=v and by_id[k]['patient_key']!=by_id[v]['patient_key'] for k,v in mapping.items())
    if sum(bool(record['future']) for record in records)<2:
        assert mapping=={} and 'CASE_EXPERIENCE' not in arms['E']
    assert all('future' not in item for item in arms['D']['CASE_EXPERIENCE']['past_only_cases'])
    assert response.status!='READY' and 'CASE_EXPERIENCE' not in arms['C']
    write_private(root/'wrong_future_mapping.private.json',mapping)
    export_run_manifest(trace.path,settings,source_root=Path(STAGE))
    assert not any(root.glob('*clinician*')) and not any(root.glob('*blind*'))
    sizes={arm:len(json.dumps(payload,ensure_ascii=False,default=str)) for arm,payload in arms.items()}
    report={'status':'VERIFIED','queries':1,'controls':len(records),'distinct_recorded_patient_keys':len(keys),
        'controls_with_future':sum(bool(record['future']) for record in records),
        'past_events':sum(len(record['past']) for record in records),
        'future_events':sum(len(record['future']) for record in records),
        'wrong_future_injected_cases':len(mapping),'fixed_knowledge_and_current_context_exact':True,
        'input_chars_by_arm':sizes,'arms_over_input_limit':[arm for arm,size in sizes.items() if size>settings.max_input_chars],
        'local_index_used':False,'knowledge_calls':False,'clinician_materials_generated':False,
        'answer_generation_executed':False,'clinical_comparability_approved':False,'trace_id':trace.trace_id,
        'scope':'one actual source-bound control construction; not the G6 hundred-question experiment or a case-enhanced answer'}
    write_private(root/'summary.json',report);print(json.dumps(report),flush=True)


try:
    asyncio.run(main())
except Exception as exc:
    write_private(root/'summary.json',{'status':'FAILED','error_type':type(exc).__name__})
    raise
