"""Compare all frozen logged inputs against recent-recorded-date selection.

Source-span coverage only; no model, live database, or clinical grading.
STAGE and OUTPUT are injected by the private server runner.
"""
import asyncio
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
from case_experience.config import Settings
from case_experience.models import BuildRequest
from case_experience.matcher_retriever import query_documents
from case_experience.run_manifest import write_private
from case_experience.summary_source import SummarySource,parse_summary,snapshot_proof
from case_experience.temporal import split


async def main():
    os.umask(0o077);os.chdir('/data/case-experience-engine')
    root=Path(OUTPUT);root.mkdir(mode=0o700,exist_ok=False)
    base=root.parent
    source_paths=[base/'logged-question-contexts-v1/cases.private.json',
                  base/'logged-question-calendar-v1/summary_snapshots.private.json']
    before={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in source_paths}
    cases=json.loads(source_paths[0].read_text());snapshots=json.loads(source_paths[1].read_text())
    assert len(cases)==116
    source=SummarySource(Settings.load());rows=[];totals=Counter()
    for case in cases:
        old=BuildRequest.model_validate(case['request'])
        saved=snapshots[case['summary_snapshot_key']];record=dict(saved['row'])
        for field in ('generated_at','created_at','updated_at'):
            if record[field] is not None:record[field]=datetime.fromisoformat(record[field])
        assert snapshot_proof(record)==saved['proof']
        timeline=parse_summary(record)
        async def get(patient_id):
            assert patient_id==timeline.patient_id
            return timeline
        source.get=get
        value=await source.context(old.query_patient_id,old.query_anchor_time.isoformat())
        new=old.model_copy(update={'current_patient_key_context':BuildRequest.model_validate(value).current_patient_key_context})
        BuildRequest.model_validate(new.model_dump())
        old_ctx=old.current_patient_key_context;new_ctx=new.current_patient_key_context
        for field in ('patient_summary','current_key_issues','current_treatments','organ_support','source_metadata'):
            assert getattr(old_ctx,field)==getattr(new_ctx,field)
        past,_=split(timeline,old.query_anchor_time,allow_retrospective=True)
        obs=[e for e in past if e.kind=='observation']
        dates=sorted({e.occurred_at.date() for e in obs})[-3:]
        selected=[e for e in obs if e.occurred_at.date() in dates]
        old_text=old_ctx.patient_summary+'\n'+old_ctx.recent_course
        new_text=new_ctx.patient_summary+'\n'+new_ctx.recent_course
        old_full={e.event_id for e in selected if e.text in old_text}
        new_full={e.event_id for e in selected if e.text in new_text}
        assert old_full<=new_full
        for event in obs[-3:]:
            header=f'[{event.event_id} {event.occurred_at.isoformat()} 摘要事件]\n'
            assert header in new_ctx.recent_course
            if event.text in old_ctx.recent_course:assert event.text in new_ctx.recent_course
        docs=query_documents(new)
        assert all(datetime.fromisoformat(d['document_time'])<=old.query_anchor_time for d in docs)
        assert all('近期范围' not in d['text'] for d in docs)
        assert all(len(d['text'])<=20000 for d in docs)
        missing=[e for e in selected if e.event_id not in new_full]
        if missing:assert '载入不完整' in new_ctx.recent_course
        row={'sample':case['sample'],'old_fully_included':len(old_full),
             'new_fully_included':len(new_full),'selected_events':len(selected),
             'remaining_incomplete_events':len(missing),
             'recent_chars':len(new_ctx.recent_course),'query_document_chars':sum(len(d['text']) for d in docs)}
        rows.append(row);totals['queries']+=1
        totals['old_fully_included_events']+=len(old_full);totals['new_fully_included_events']+=len(new_full)
        totals['remaining_incomplete_events']+=len(missing)
        totals['queries_with_more_full_events']+=len(new_full)>len(old_full)
    assert before=={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in source_paths}
    write_private(root/'details.private.json',rows)
    report={'status':'VERIFIED',**dict(totals),'baseline_fully_included_events_preserved':True,
            'non_recent_context_fields_unchanged':True,'source_files_unchanged':True,
            'future_document_dates':0,'max_recent_chars':max(r['recent_chars'] for r in rows),
            'max_query_document_chars':max(r['query_document_chars'] for r in rows),
            'details_sha256':hashlib.sha256((root/'details.private.json').read_bytes()).hexdigest(),
            'model_calls':False,'live_database_reads':False,'clinical_validation':False,
            'scope':'all 116 frozen questions; last three recorded dates, not continuous 72 hours'}
    write_private(root/'summary.json',report);print(json.dumps(report))


asyncio.run(main())
