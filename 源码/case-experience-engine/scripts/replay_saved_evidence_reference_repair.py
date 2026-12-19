"""Apply the production evidence correction payload to the saved rejected batch."""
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
from case_experience.engine import validate_slice,SLICE_GOALS
from case_experience.models import SliceBatch
from case_experience.provider import Models
from case_experience.temporal import BoundaryError

root=Path(__file__).resolve().parent
os.umask(0o077)
os.chdir('/data/case-experience-engine')
original=next(path for path in Path(globals().get('ORIGINAL_TRACES',
    '/data/.ce-remediation-20261111/q031-complete-candidate-v2/traces')).iterdir()
              if path.is_dir())
rejected=[]
for path in original.glob('model_evidence_*.json'):
    saved=json.loads(path.read_text())
    if saved.get('status')!='validated':continue
    payload=json.loads(saved['messages'][1]['content'])
    if 'validation_feedback' in payload:continue
    batch=SliceBatch.model_validate(saved['output'])
    cases={case['case_id']:case for case in payload['cases']}
    feedback={};details={}
    for item in batch.cases:
        try:validate_slice(item,cases[item.case_id],set(payload['plan']['case_goals']))
        except BoundaryError as exc:
            feedback[item.case_id]=str(exc)
            details[item.case_id]=getattr(exc,'details',None)
    if feedback:rejected.append((path,payload,batch,feedback,details))
assert len(rejected)==1
source,payload,previous,feedback,details=rejected[0]
settings=Settings.load()
trace=Trace(root/'traces','SAVED_EVIDENCE_REFERENCE_REPAIR',settings)
trace.save('source_proof',{'original_model_record_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
                          'candidate_stage':STAGE,'scope':'one frozen evidence correction; no full retrieval replay'})
correction={**payload,'validation_feedback':feedback,'validation_details':details,
            'previous_output':previous.model_dump(mode='json'),
            'correction_instruction':'修正引用校验错误。每条经验必须含 future_events 中的事件，不得把 Anchor 前的风险信号当作随后发生的风险。仅有 Past 的内容移到 limitations。不要补造事实或引用。'}
trace.save('correction_input',correction)

async def main():
    result={'status':'FAILED','scope':'saved rejected evidence batch; exactly one production correction call',
            'input_cases':len(payload['cases']),
            'reference_error_types':dict(Counter(value['reference_type'] for value in details.values() if value and 'reference_type' in value)),
            'goal_error_fields':dict(Counter(value['field'] for value in details.values() if value and 'goal' in value))}
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        try:
            models=Models(settings,http)
            proposed=await models.call('evidence',correction,SliceBatch,trace)
            assert {item.case_id for item in proposed.cases}=={item.case_id for item in previous.cases}
            assert len(proposed.cases)==len(previous.cases)
            cases={case['case_id']:case for case in payload['cases']}
            for item in proposed.cases:
                validate_slice(item,cases[item.case_id],set(payload['plan']['case_goals']))
            def claims(batch):
                return {(item.case_id,field):[claim.text for claim in getattr(item,field)]
                        for item in batch.cases for field in SLICE_GOALS}
            trace.save('validated_evidence',proposed)
            previous_claims=claims(previous);new_claims=claims(proposed)
            affected={(case_id,value['field']) for case_id,value in details.items() if value and 'goal' in value}
            result.update(status='FINISHED',reference_validation_passed=True,
                          claim_text_unchanged=previous_claims==new_claims,
                          unaffected_claim_text_unchanged=all(texts==new_claims[key]
                              for key,texts in previous_claims.items() if key not in affected),
                          final_treatment_reference_count=sum(len(item.treatment_refs) for item in proposed.cases))
        except Exception as exc:
            result['error_type']=type(exc).__name__
            if isinstance(exc,BoundaryError):trace.save('rejected_output_reason',{'code':str(exc),'details':getattr(exc,'details',None)})
    trace.save('result',result)
    (root/'summary.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result),flush=True)

asyncio.run(main())
