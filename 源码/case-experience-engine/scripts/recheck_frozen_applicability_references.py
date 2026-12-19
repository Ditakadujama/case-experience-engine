"""Apply the candidate's targeted correction to saved real reference failures."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

import httpx

directory=Path(__file__).resolve().parent
root=Path('/data/.ce-remediation-20261111/frozen-cohort-replay-v6')
sys.path.insert(0,STAGE+'/src')
os.umask(0o077)
os.chdir('/data/case-experience-engine')
from case_experience.applicability import enforce_requirements, past_observation_book
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.engine import model_past, recheck_applicability_references
from case_experience.models import Applicability,BuildRequest,PastCase,Plan
from case_experience.provider import Models

def read(path):
    return json.loads(path.read_text())

def input_batches():
    for index in range(1,24):
        sample=f'Q{index:03d}'
        trace=next((root/'traces').glob('FROZEN_V6_'+sample+'_*'))
        bound=read(trace/'04_applicability.json')
        if not isinstance(bound,list):continue
        by_case={item['case_id']:Applicability.model_validate(item) for item in bound}
        failures={key for key,value in by_case.items() if value.source_validation_errors}
        if not failures:continue
        raw=read(trace/'00_question.json')
        raw.pop('use_case',None)
        req=BuildRequest.model_validate(raw)
        plan=Plan.model_validate(read(trace/'01_case_plan.json'))
        case_records={row['case_id']:PastCase.model_validate(row) for row in read(trace/'03_reranked_cases.json')}
        for file in sorted(trace.glob('model_applicability_*.json')):
            saved=read(file)
            if saved.get('status')!='validated':continue
            payload=json.loads(saved['messages'][1]['content'])
            affected=[row['case_id'] for row in payload['cases'] if row['case_id'] in failures]
            if not affected:continue
            checked=[by_case[row['case_id']] for row in payload['cases']]
            past_payloads={value.case_id:model_past(case_records[value.case_id]) for value in checked}
            books={key:past_observation_book(value) for key,value in past_payloads.items()}
            assert all(list(books[row['case_id']].values())==row['past_observations'] for row in payload['cases'])
            current_book={row['ref']:row for row in payload['CURRENT_PATIENT']['observations']}
            yield sample,req,plan,payload,current_book,past_payloads,books,checked,file
            failures.difference_update(affected)
        assert not failures

async def main():
    settings=Settings.load()
    counts=Counter()
    rows=[]
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=Models(settings,http)
        for number,batch in enumerate(input_batches(),1):
            sample,req,plan,payload,current,pasts,books,checked,source=batch
            previous={value.case_id:value.model_copy(deep=True) for value in checked}
            rejections=[{'case_id':value.case_id,**error}
                        for value in checked for error in value.source_validation_errors]
            topics=payload['comparison_topics']
            trace=Trace(directory/'traces',f'REF_CORRECTION_{number:03d}',settings)
            trace.save('source_record',{'saved_model_input_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
                                        'sample':sample,'original_source_rejections':rejections})
            corrected,repair=await recheck_applicability_references(
                models,trace,payload,req,topics,current,pasts,books,checked,rejections)
            invalid={(row['case_id'],row['topic']) for row in rejections}
            transitions=Counter()
            unchanged=0
            gained=0
            for value in corrected:
                old=previous[value.case_id]
                old_topics={row.topic:row for row in old.topic_comparisons}
                for item in value.topic_comparisons:
                    if (value.case_id,item.topic) in invalid:
                        transitions[item.relation]+=1
                    else:
                        assert item==old_topics[item.topic]
                        unchanged+=1
                rechecked=enforce_requirements(value,plan)
                gained+=rechecked.usable and not old.usable
            result={'batch':number,'sample':sample,'repair':repair,'final_repaired_topic_relations':dict(transitions),
                    'previously_bound_topics_unchanged':unchanged,'newly_usable_candidates':gained}
            trace.save('correction_result',result)
            rows.append(result)
            counts.update({'batches':1,'initial_rejected_topics':len(rejections),'unchanged_topics':unchanged,
                'newly_usable_candidates':gained})
            counts.update({'rechecked_'+key:value for key,value in transitions.items()})
            print(json.dumps(result),flush=True)
    report={'status':'FINISHED','counts':dict(counts),'rows':rows,
        'scope':'original saved query and past source inputs; no new answers or changes to the original replay'}
    (directory/'summary.json').write_text(json.dumps(report,indent=2))
    print(json.dumps(report),flush=True)

asyncio.run(main())
