"""One fixed query, all five research arms, exact inputs and real guarded models.

No new retrieval or knowledge lookup. No doctor blind-evaluation files. Research
controls do not become clinically approved case experience or patient advice.
"""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
from time import perf_counter
import sys

sys.path.insert(0,STAGE+'/src')
import httpx
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.evaluation import research_arms
from case_experience.models import BuildRequest,BuildResponse,AnswerDraft,Guard
from case_experience.provider import Models
from case_experience.research_pack import unpack_records
from case_experience.run_manifest import write_private

root=Path(__file__).resolve().parent
os.umask(0o077);os.chdir('/data/case-experience-engine')
parent=root.parent/'live-research-controls-v1'
source_summary=json.loads((parent/'summary.json').read_text())
source=parent/'traces'/source_summary['trace_id']/'research_control_records.json'
records=json.loads(source.read_text())
original=next((root.parent/'targeted-candidate-replay-v9/traces').glob('FROZEN_V9_Q031_*'))
raw=json.loads((original/'00_question.json').read_text());raw.pop('use_case',None)
fixed=json.loads((original/'09_fixed_knowledge.json').read_text())
raw.update(fixed_knowledge=fixed,retrieve_fixed_knowledge=False,plan_token=None)
request=BuildRequest.model_validate(raw)
response=BuildResponse.model_validate_json((original/'response.json').read_text())
settings=Settings.load().model_copy(update={'runs_dir':root/'traces'})
arms,mapping=research_arms(request,response,original,control_records=records,compact_controls=True)
assert unpack_records(arms['B']['CASE_EXPERIENCE']['record_pack'])==records
assert unpack_records(arms['D']['CASE_EXPERIENCE']['record_pack'])==[
    {key:value for key,value in record.items() if key!='future'} for record in records]
assert mapping and all(key!=value for key,value in mapping.items())
assert 'CASE_EXPERIENCE' not in arms['C']
conditions={'A':'FIXED_ONLY','B':'NAIVE_HISTORY','C':'CASE_UNAVAILABLE_FALLBACK',
            'D':'PAST_ONLY','E':'WRONG_FUTURE_CONTROL'}
base_context=arms['A']['CURRENT_PATIENT']
sizes={}
for arm,payload in arms.items():
    assert payload['CURRENT_PATIENT']==base_context and payload['FIXED_KNOWLEDGE']==fixed
    sizes[arm]=len(json.dumps(payload,ensure_ascii=False,default=str,separators=(',',':')))
    assert sizes[arm]<=settings.max_input_chars
    write_private(root/(arm+'.input.private.json'),payload)
write_private(root/'protocol.json',{'query':'Q031','conditions':conditions,'input_chars':sizes,
    'candidate_stage':STAGE,'source_records_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
    'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    'records':len(records),'past_events':sum(len(record['past']) for record in records),
    'future_events':sum(len(record['future']) for record in records),'knowledge_calls':False,
    'clinical_validation':False,'clinician_materials_generated':False,
    'scope':'five preselected real model generations from one frozen research input; no full clinical enhancement claim'})
write_private(root/'wrong_future_mapping.private.json',mapping)


async def main():
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=Models(settings,http)
        async def generate(arm,payload):
            trace=Trace(settings.runs_dir,'Q031_ARM_'+arm,settings)
            trace.save('00_question',request);trace.save('10_final_input',payload)
            started=perf_counter()
            result={'arm':arm,'condition':conditions[arm],'trace_id':trace.trace_id,'status':'FAILED',
                    'answer':None,'corrected':False,'case_enhanced':False}
            try:
                async with asyncio.timeout(min(settings.answer_timeout_ms/1000,420)):
                    draft=await models.call('reasoner',payload,AnswerDraft,trace,reasoner=True,compact_json=True)
                    trace.save('11_draft_answer',draft)
                    guard=await models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                    trace.save('12_guard',guard)
                    if not guard.passed():
                        result['corrected']=True
                        draft=await models.call('reasoner',{**payload,'DRAFT':draft.answer,'GUARD_ERRORS':guard.model_dump()},
                                                AnswerDraft,trace,reasoner=True,compact_json=True)
                        trace.save('11_corrected_answer',draft)
                        guard=await models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                        trace.save('12_guard_after_correction',guard)
                result.update(status='READY' if guard.passed() else 'UNVERIFIED',
                              answer=draft.answer if guard.passed() else None,final_guard=guard.model_dump())
            except Exception as exc:
                result['error_type']=type(exc).__name__
            result['elapsed_ms']=round((perf_counter()-started)*1000,3)
            for path in trace.path.glob('model_*.json'):
                record=json.loads(path.read_text())
                if 'messages' not in record:continue
                content=record['messages'][1]['content'];sent=json.loads(content)
                assert sent['CURRENT_PATIENT']==payload['CURRENT_PATIENT'] and sent['FIXED_KNOWLEDGE']==fixed
                assert record['encoded_input_sha256']==hashlib.sha256(content.encode()).hexdigest()
                assert record['input_serialization']=='compact_json'
            trace.save('13_final_answer',result)
            write_private(root/(arm+'.result.private.json'),result)
            public={key:value for key,value in result.items() if key not in {'answer','trace_id'}}
            print(json.dumps(public),flush=True)
            return public
        results=await asyncio.gather(*(generate(arm,payload) for arm,payload in arms.items()))
    report={'status':'FINISHED','arms':len(results),'statuses':dict(Counter(item['status'] for item in results)),
            'results':results,'case_enhanced_answers':0,'clinical_validation':False,
            'clinician_materials_generated':False,'scope':'one-query five-arm component pilot, not the G6 hundred-question experiment'}
    write_private(root/'summary.json',report);print(json.dumps(report),flush=True)


asyncio.run(main())
