"""Recheck all previously UNKNOWN projects whose same-day source is newly visible."""
import asyncio
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, STAGE+'/src')
import httpx
from case_experience.applicability import (
    SourceApplicabilityBatch, bind_source_selections, enforce_requirements, past_observation_book, validate_comparison)
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.engine import model_past
from case_experience.models import Applicability, BuildRequest, GroundedApplicability, PastCase, Plan
from case_experience.provider import Models
from case_experience.temporal import comparison_time, event_payload

directory = Path(__file__).resolve().parent
root = Path(globals().get('REPLAY_ROOT', '/data/.ce-remediation-20261111/frozen-cohort-replay-v8'))
earlier_days = globals().get('EARLIER_DAYS', 0)
os.umask(0o077)
os.chdir('/data/case-experience-engine')
settings = Settings.load()


def load(path):
    return json.loads(path.read_text())


def norm(text):
    return ''.join(text.split()).casefold()


def work_items():
    for trace in sorted((root/'traces').iterdir()):
        if earlier_days and not (trace/'answer_response.json').is_file():
            continue
        result = trace/'04_applicability.json'
        if not result.is_file():
            continue
        checked = load(result)
        if not isinstance(checked, list):
            continue
        originals = {row['case_id']: Applicability.model_validate(row) for row in checked}
        cases = {row['case_id']: PastCase.model_validate(row) for row in load(trace/'03_reranked_cases.json')}
        request = load(trace/'00_question.json')
        request.pop('use_case', None)
        req = BuildRequest.model_validate(request)
        plan = Plan.model_validate(load(trace/'01_case_plan.json'))
        seen = set()
        for source in sorted(trace.glob('model_applicability_*.json')):
            record = load(source)
            if 'messages' not in record:
                continue
            saved = json.loads(record['messages'][1]['content'])
            if 'validation_feedback' in saved:
                continue
            topics = saved['comparison_topics']
            current_book = {row['ref']:row for row in saved['CURRENT_PATIENT']['observations']}
            for old in saved['cases']:
                case_id = old['case_id']
                if case_id in seen or case_id not in originals:
                    continue
                seen.add(case_id)
                case, original = cases[case_id], originals[case_id]
                past = model_past(case,topics)
                old_events = {row['event_id'] for row in old['past_observations']}
                old_texts = [norm(row['text']) for row in old['past_observations']]
                if earlier_days:
                    unknown = [norm(row.topic) for row in original.topic_comparisons
                               if row.relation=='UNKNOWN' and not any(norm(row.topic) in text for text in old_texts)]
                    selected = {row['event_id'] for row in past['past_state']}
                    for event in case.past_state:
                        days = (case.anchor_time.date()-event.occurred_at.astimezone(case.anchor_time.tzinfo).date()).days
                        if (1 <= days <= earlier_days and event.event_id not in selected
                                and comparison_time(event) <= case.anchor_time
                                and any(term in norm(event.text) for term in unknown)):
                            past['past_state'].append(event_payload(event,case.anchor_time))
                book = past_observation_book(past)
                added = [row for row in book.values() if row['event_id'] not in old_events
                         and ((1 <= (case.anchor_time.date()-datetime.fromisoformat(row['occurred_at']).astimezone(case.anchor_time.tzinfo).date()).days <= earlier_days)
                              if earlier_days else datetime.fromisoformat(row['occurred_at']).date()==case.anchor_time.date())]
                targeted = [row.topic for row in original.topic_comparisons
                            if row.relation=='UNKNOWN' and not any(norm(row.topic) in text for text in old_texts)
                            and any(norm(row.topic) in norm(fragment['text']) for fragment in added)]
                if targeted:
                    payload = {**saved, 'comparison_topics':targeted,
                               'cases':[{**old,'past_observations':list(book.values())}]}
                    if earlier_days:
                        payload['comparison_time_instruction'] = (
                            '新增原文来自比较日前1至3天。核对时间与持续性，早先一次记载不能直接视为比较时点当前状态，'
                            '不能确认仍适用时标为UNKNOWN。')
                    yield trace.name.split('_')[2], source, req, plan, topics, current_book, past, book, original, payload


async def main():
    items=list(work_items())
    targeted_count=sum(len(item[-1]['comparison_topics']) for item in items)
    assert targeted_count==globals().get('EXPECTED_TARGETS',29)
    semaphore=asyncio.Semaphore(2)
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=Models(settings,http)

        async def check(number,item):
            sample,source,req,plan,topics,current,past,book,original,payload=item
            trace=Trace(directory/'traces',f'SAME_DAY_{number:03d}',settings)
            trace.save('source_proof',{'original_model_input_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
                                      'candidate_stage':STAGE,'scope':'original UNKNOWN topics with newly selected pre-anchor spans',
                                      'lookback_days':earlier_days})
            targets=payload['comparison_topics']
            result={'sample':sample,'targeted_topics':len(targets),'status':'FAILED'}
            async with semaphore:
                try:
                    out=await models.call('applicability',payload,SourceApplicabilityBatch,trace)
                    assert len(out.cases)==1 and out.cases[0].case_id==original.case_id
                    assert {row.topic for row in out.cases[0].topic_comparisons}==set(targets)
                    updated,errors=bind_source_selections(out.cases[0],req,past,targets,current,book)
                    merged={row.topic:row for row in original.model_copy(deep=True).topic_comparisons}
                    merged.update({row.topic:row for row in updated.topic_comparisons})
                    checked=validate_comparison(GroundedApplicability(case_id=original.case_id,
                        topic_comparisons=list(merged.values())),req,past,topics)
                    checked=enforce_requirements(checked,plan)
                    for old in original.topic_comparisons:
                        if old.topic not in targets:
                            new=next(row for row in checked.topic_comparisons if row.topic==old.topic)
                            assert (new.relation,new.current_observation,new.past_observation,new.past_event_ref)==(
                                old.relation,old.current_observation,old.past_observation,old.past_event_ref)
                    trace.save('rechecked_applicability',checked)
                    result.update(status='RECHECKED',relations=dict(Counter(row.relation for row in updated.topic_comparisons)),
                                  rejected_references=len(errors),newly_usable=checked.usable and not original.usable)
                except Exception as exc:
                    result['error_type']=type(exc).__name__
            trace.save('result',result)
            (directory/f'S{number:03d}.result.json').write_text(json.dumps(result,indent=2))
            return result

        rows=await asyncio.gather(*(check(number,item) for number,item in enumerate(items,1)))
    counts=Counter()
    for row in rows:
        counts.update(row.get('relations',{}))
    summary={'status':'FINISHED','case_query_pairs':len(rows),'targeted_topics':targeted_count,
             'statuses':dict(Counter(row['status'] for row in rows)),'rechecked_relations':dict(counts),
             'newly_usable_candidates':sum(row.get('newly_usable',False) for row in rows),
             'scope':'frozen applicability stage with revised Past selection'}
    (directory/'summary.json').write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary),flush=True)


asyncio.run(main())
