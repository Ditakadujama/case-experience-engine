"""One corrective call per failed frozen screening batch; retain both attempts."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Literal

sys.path.insert(0,STAGE+'/src')
import httpx
from pydantic import BaseModel,ConfigDict,Field,ValidationError
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.run_manifest import write_private
import case_experience.provider as provider


class Selection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sample:str
    kind:Literal['PATIENT_CLINICAL','GENERAL_MEDICAL','EXTRACTION_OR_DOCUMENT_TASK',
                 'TECHNICAL_OR_NONCLINICAL','UNCERTAIN']
    category:Literal['SUMMARY','DIAGNOSIS','RISK','TREATMENT','NURSING','MDT','PREDICTION','FACT_QUERY','OTHER','UNCERTAIN']
    evidence_quote:str=Field(min_length=1,max_length=120)


class Batch(BaseModel):
    model_config=ConfigDict(extra='forbid')
    selections:list[Selection]


def issues(batch,sources):
    errors=[];counts=Counter(row.sample for row in batch.selections)
    if len(batch.selections)!=len(sources) or set(counts)!=set(sources):
        errors.append({'code':'SAMPLE_SET_MISMATCH','allowed_samples':list(sources)})
    for row in batch.selections:
        if counts[row.sample]!=1:errors.append({'sample':row.sample,'code':'DUPLICATE_SAMPLE'})
        if row.sample in sources and row.evidence_quote not in sources[row.sample]:
            errors.append({'sample':row.sample,'code':'QUOTE_NOT_LITERAL','required':'exact substring of this question, 1–120 characters'})
    return errors


async def main():
    root=Path(__file__).resolve().parent;os.umask(0o077);os.chdir('/data/case-experience-engine')
    original=root.parent/'logged-question-screen-v1'
    terminal=json.loads((original/'summary.json').read_text());assert terminal['status']=='FINISHED'
    protocol=json.loads((original/'protocol.json').read_text())
    prompt=(original/'question_screen.txt').read_text()
    assert hashlib.sha256(prompt.encode()).hexdigest()==protocol['prompt_sha256']
    (root/'question_screen.txt').write_text(prompt)
    provider.PROMPT_ROOT=root;provider.PROMPT_VERSION='logged-question-screen-1.0.0'
    settings=Settings.load().model_copy(update={'runs_dir':root/'traces','max_output_tokens':3500})
    prepared=[]
    for path in sorted(original.glob('batch_*.json')):
        result=json.loads(path.read_text())
        if result['status']!='FAILED':continue
        trace=original/'traces'/result['trace_id']
        records=json.loads((trace/'source_records.json').read_text())
        sources={row['sample']:row['source_row']['question'] for row in records}
        calls=[json.loads(p.read_text()) for p in trace.glob('model_question_screen_*.json')]
        calls=[record for record in calls if 'messages' in record]
        assert len(calls)==1
        record=calls[0];payload=json.loads(record['messages'][1]['content'])
        assert payload['questions']==[{'sample':row['sample'],'question':row['source_row']['question']} for row in records]
        try:
            parsed=Batch.model_validate_json(record['raw_response']['choices'][0]['message']['content'])
            feedback=issues(parsed,sources)
        except ValidationError as exc:
            feedback=[{'code':error['type'],'location':list(error['loc'])} for error in exc.errors(include_input=False)]
        assert feedback
        prepared.append({'batch':path.name,'original_trace_id':result['trace_id'],'records':records,
                         'payload':payload,'feedback':feedback})
    assert len(prepared)==7 and sum(len(item['records']) for item in prepared)==70
    write_private(root/'protocol.json',{'failed_batches':7,'failed_questions':70,'attempts_per_batch':1,
        'original_protocol_sha256':hashlib.sha256((original/'protocol.json').read_bytes()).hexdigest(),
        'original_source_sha256':protocol['source_sha256'],'prompt_sha256':protocol['prompt_sha256'],
        'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'original_question_text_changed':False,'original_results_overwritten':False,
        'clinical_validation':False,'knowledge_calls':False})
    limit=asyncio.Semaphore(3)
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=provider.Models(settings,http)
        async def correct(item):
            async with limit:
                trace=Trace(settings.runs_dir,'QUESTION_RECHECK_'+item['batch'].removesuffix('.json'),settings)
                trace.save('source_records',item['records']);trace.save('original_failure',{
                    'trace_id':item['original_trace_id'],'validation_errors':item['feedback']})
                payload={**item['payload'],'VALIDATION_ERRORS':item['feedback']}
                result={'batch':item['batch'],'samples':len(item['records']),'trace_id':trace.trace_id}
                try:
                    async with asyncio.timeout(180):
                        output=await models.call('question_screen',payload,Batch,trace,compact_json=True)
                    sources={row['sample']:row['source_row']['question'] for row in item['records']}
                    errors=issues(output,sources)
                    if errors:
                        trace.save('remaining_validation_errors',errors)
                        raise ValueError('SCREEN_REFERENCE_CHECK_FAILED')
                    trace.save('validated_screen',output)
                    result.update(status='VALIDATED',kinds=dict(Counter(row.kind for row in output.selections)),
                                  categories=dict(Counter(row.category for row in output.selections)))
                except Exception as exc:result.update(status='FAILED',error_type=type(exc).__name__)
                trace.save('result',result);write_private(root/item['batch'],result)
                print(json.dumps({key:value for key,value in result.items() if key!='trace_id'}),flush=True)
                return result
        results=await asyncio.gather(*(correct(item) for item in prepared))
    kinds=Counter();categories=Counter()
    for row in results:kinds.update(row.get('kinds',{}));categories.update(row.get('categories',{}))
    report={'status':'FINISHED','planned_questions':70,'validated_questions':sum(row['samples'] for row in results if row['status']=='VALIDATED'),
        'failed_questions':sum(row['samples'] for row in results if row['status']=='FAILED'),
        'model_screen_kinds':dict(kinds),'model_screen_categories':dict(categories),
        'original_failures_retained':True,'question_text_changed':False,'clinical_answers_generated':0,
        'clinical_validation':False,'g6_questions_completed':0,'knowledge_calls':False}
    write_private(root/'summary.json',report);print(json.dumps(report),flush=True)


asyncio.run(main())
