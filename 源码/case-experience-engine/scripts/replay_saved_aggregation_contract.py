"""Replay the saved Q031 aggregation with explicit per-field citation permissions."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

import httpx
sys.path.insert(0,STAGE+'/src')
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.engine import aggregation_reference_contract,aggregation_coverage_contract,validate_bundle
from case_experience.models import Bundle,Guard,PastCase
from case_experience.provider import Models
from case_experience.temporal import BoundaryError

root=Path(__file__).resolve().parent
os.umask(0o077)
os.chdir('/data/case-experience-engine')
original=next(path for path in Path(globals().get('ORIGINAL_TRACES',
    '/data/.ce-remediation-20261111/frozen-cohort-replay-v6/traces')).glob(
    globals().get('ORIGINAL_PATTERN','FROZEN_V6_Q031_*')) if path.is_dir())
saved=[]
for path in original.glob('model_aggregate_*.json'):
    record=json.loads(path.read_text())
    if record.get('status')=='validated':
        payload=json.loads(record['messages'][1]['content'])
        if 'validation_feedback' not in payload:saved.append((path,payload))
assert len(saved)==1
source,payload=saved[0]
units=payload['evidence_units']
ids={unit['case_id'] for unit in units}
cases=[PastCase.model_validate(row) for row in json.loads((original/'03_reranked_cases.json').read_text()) if row['case_id'] in ids]
goals=set(payload['plan']['case_goals'])
payload['allowed_evidence_by_field']=aggregation_reference_contract(units,goals)
payload['citation_coverage']=aggregation_coverage_contract(units,goals)
settings=Settings.load()
trace=Trace(root/'traces','Q031_AGGREGATION_CONTRACT',settings)
trace.save('source_proof',{'original_input_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),'candidate_stage':STAGE})
trace.save('aggregate_input',payload)

async def main():
    result={'sample':'Q031','case_count':len(cases),'evidence_units':len(units),
            'categories':dict(Counter(unit['category'] for unit in units)),
            'scope':'frozen aggregation stage only; normal source and goal validation retained'}
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=Models(settings,http)
        try:
            bundle=await models.call('aggregate',payload,Bundle,trace,reasoner=True)
            try:validate_bundle(bundle,units,cases,goals,payload['pre_anchor_ref_map'])
            except BoundaryError as exc:
                trace.save('validation_feedback',{'code':str(exc),'details':getattr(exc,'details',None)})
                bundle=await models.call('aggregate',{**payload,'previous_output':bundle.model_dump(mode='json'),
                    'validation_feedback':str(exc),'validation_details':getattr(exc,'details',None),
                    'correction_instruction':'按允许证据编号校正引用，只修正指定问题，不增造事实或来源。'},Bundle,trace,reasoner=True)
                validate_bundle(bundle,units,cases,goals,payload['pre_anchor_ref_map'])
            trace.save('validated_bundle',bundle)
            result['aggregation_valid']=True
            result['case_useful']=bundle.case_useful
            final=json.loads((original/'10_final_input.json').read_text())
            guard=await models.call('guard',{**{key:value for key,value in final.items() if key!='CASE_EXPERIENCE'},
                'CASE_EXPERIENCE':{'case_evidence_units':units},
                'DRAFT':bundle.model_dump(mode='json',exclude={'case_evidence_units'})},Guard,trace)
            trace.save('bundle_guard',guard)
            result.update(status='FINISHED',bundle_guard_passed=guard.passed(),guard_flags=guard.model_dump())
        except Exception as exc:
            result.update(status='FAILED',error_type=type(exc).__name__)
            if isinstance(exc,BoundaryError):result['validation_failed']=True
        trace.save('result',result)
    (root/'summary.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result),flush=True)

asyncio.run(main())
