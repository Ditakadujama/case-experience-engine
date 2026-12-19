"""Replay the exact frozen input whose evidence response hit the old token cap."""
import ast
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
import httpx
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.engine import validate_slice,units_from
from case_experience.models import SliceBatch
from case_experience.provider import Models

root=Path(__file__).resolve().parent
os.umask(0o077)
os.chdir('/data/case-experience-engine')
original_root=Path('/data/.ce-remediation-20261111/comparable-slice-extraction-v1')
original=next(path for path in (original_root/'traces').iterdir()
              if (path/'standalone_result.json').is_file()
              and json.loads((path/'standalone_result.json').read_text())['sample']=='S010')
records=[]
for path in original.glob('model_evidence_*.json'):
    value=json.loads(path.read_text())
    if 'messages' in value and any(choice.get('finish_reason')=='length'
                                  for choice in value.get('raw_response',{}).get('choices',[])):
        records.append((path,value))
assert len(records)==1
source,saved=records[0]
payload=json.loads(saved['messages'][1]['content'])
old_stage=json.loads((original_root/'protocol.json').read_text())['candidate_stage']
tree=ast.parse((Path(old_stage)/'src/case_experience/provider.py').read_text())
old_limit=next(ast.literal_eval(node.value)['evidence'] for node in tree.body
               if isinstance(node,ast.Assign) and any(isinstance(target,ast.Name) and target.id=='STAGE_TOKEN_LIMITS'
                                                     for target in node.targets))
settings=Settings.load()
trace=Trace(root/'traces','SAVED_TRUNCATED_EVIDENCE',settings)
trace.save('source_proof',{'original_record_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
                          'old_candidate':old_stage,'new_candidate':STAGE,
                          'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
trace.save('frozen_input',payload)

async def main():
    result={'status':'FAILED','previous_finish_reason':'length','previous_stage_token_limit':old_limit,
            'scope':'single frozen evidence model call; no planner, retrieval, bundle or final answer replay'}
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        try:
            batch=await Models(settings,http).call('evidence',payload,SliceBatch,trace)
            actual=next(json.loads(path.read_text()) for path in trace.path.glob('model_evidence_*.json')
                        if not path.name.endswith('_failure.json'))
            assert actual['messages']==saved['messages']
            result.update(input_and_system_prompt_exact=True,new_stage_token_limit=actual['max_output_tokens'],
                          finish_reason=actual['raw_response']['choices'][0].get('finish_reason'))
            cases={case['case_id']:case for case in payload['cases']}
            assert len(batch.cases)==len(cases) and {item.case_id for item in batch.cases}==set(cases)
            for item in batch.cases:validate_slice(item,cases[item.case_id],set(payload['plan']['case_goals']))
            units=units_from(batch.cases,cases)
            trace.save('validated_evidence',batch)
            trace.save('evidence_units',{'case_evidence_units':units})
            result.update(status='FINISHED',reference_validation_passed=True,evidence_units=len(units))
        except Exception as exc:result['error_type']=type(exc).__name__
    trace.save('result',result)
    (root/'summary.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result),flush=True)

asyncio.run(main())
