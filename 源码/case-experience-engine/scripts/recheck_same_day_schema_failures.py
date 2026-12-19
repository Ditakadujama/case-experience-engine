"""Correct the two schema-rejected same-day source judgments once."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
import httpx
from case_experience.applicability import (
    SourceApplicabilityBatch, bind_source_selections, enforce_requirements, past_observation_book, validate_comparison)
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.engine import model_past
from case_experience.models import Applicability,BuildRequest,GroundedApplicability,PastCase,Plan
from case_experience.provider import Models

root=Path(__file__).resolve().parent
parent=root.parent/'same-day-applicability-recheck-v1'
frozen=root.parent/'frozen-cohort-replay-v8/traces'
os.umask(0o077)
os.chdir('/data/case-experience-engine')
settings=Settings.load()


def read(path):
    return json.loads(path.read_text())


async def main():
    targets=[path for path in (parent/'traces').iterdir()
             if path.is_dir() and read(path/'result.json')['status']=='FAILED']
    assert len(targets)==2
    results=[]
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=Models(settings,http)
        for index,old in enumerate(targets,1):
            record_path=next(path for path in old.glob('model_applicability_*.json')
                             if 'messages' in read(path))
            record=read(record_path)
            payload=json.loads(record['messages'][1]['content'])
            content=record['raw_response']['choices'][0]['message']['content']
            try:
                SourceApplicabilityBatch.model_validate_json(content)
                raise AssertionError('Expected a rejected schema')
            except Exception as exc:
                assert type(exc).__name__=='ValidationError'
                feedback=exc.errors(include_input=False,include_context=False)
            sample=read(old/'result.json')['sample']
            original_trace=next(frozen.glob('FROZEN_V8_'+sample+'_*'))
            case_id=payload['cases'][0]['case_id']
            previous=next(Applicability.model_validate(row) for row in read(original_trace/'04_applicability.json')
                          if row['case_id']==case_id)
            case=next(PastCase.model_validate(row) for row in read(original_trace/'03_reranked_cases.json')
                      if row['case_id']==case_id)
            plan=Plan.model_validate(read(original_trace/'01_case_plan.json'))
            req_data=read(original_trace/'00_question.json')
            req_data.pop('use_case',None)
            req=BuildRequest.model_validate(req_data)
            all_topics=[row.topic for row in previous.topic_comparisons]
            past=model_past(case,all_topics)
            book=past_observation_book(past)
            assert list(book.values())==payload['cases'][0]['past_observations']
            current={row['ref']:row for row in payload['CURRENT_PATIENT']['observations']}
            trace=Trace(root/'traces',f'SCHEMA_{index:02d}',settings)
            trace.save('source_proof',{'parent_record_sha256':hashlib.sha256(record_path.read_bytes()).hexdigest()})
            result={'sample':sample,'status':'FAILED','schema_error_types':dict(Counter(row['type'] for row in feedback))}
            try:
                corrected=await models.call('applicability',{**payload,'previous_output':content,
                    'validation_feedback':feedback,'correction_instruction':'修正JSON结构，只返回comparison_topics列出的项目和输入病例。保留原文来源约束，无依据须UNKNOWN。'},
                    SourceApplicabilityBatch,trace)
                assert len(corrected.cases)==1 and corrected.cases[0].case_id==case_id
                topics=payload['comparison_topics']
                assert {row.topic for row in corrected.cases[0].topic_comparisons}==set(topics)
                bound,errors=bind_source_selections(corrected.cases[0],req,past,topics,current,book)
                merged={row.topic:row for row in previous.model_copy(deep=True).topic_comparisons}
                merged.update({row.topic:row for row in bound.topic_comparisons})
                value=validate_comparison(GroundedApplicability(case_id=case_id,topic_comparisons=list(merged.values())),
                                          req,past,all_topics)
                value=enforce_requirements(value,plan)
                trace.save('rechecked_applicability',value)
                result.update(status='RECHECKED',relations=dict(Counter(row.relation for row in bound.topic_comparisons)),
                              rejected_references=len(errors),newly_usable=value.usable and not previous.usable)
            except Exception as exc:
                result['error_type']=type(exc).__name__
            trace.save('result',result)
            results.append(result)
    summary={'status':'FINISHED','calls':len(results),'results':results,
             'scope':'one schema correction per rejected source judgment; frozen case and current inputs'}
    (root/'summary.json').write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary),flush=True)


asyncio.run(main())
