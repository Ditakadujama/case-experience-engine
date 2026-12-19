"""Prepare all eligible logged questions as date-aligned retrospective inputs.

Not contemporaneous state reconstruction. No knowledge lookup or clinical answer.
The date-only +08:00 anchor is an explicit engineering convention; original
question datetime and its unknown timezone remain in the private manifest.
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
from case_experience.engine import current_input
from case_experience.models import BuildRequest
from case_experience.run_manifest import write_private
from case_experience.summary_source import SummarySource,parse_summary,snapshot_proof


async def main():
    runner_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    os.umask(0o077);os.chdir('/data/case-experience-engine')
    root=Path(OUTPUT);root.mkdir(mode=0o700,exist_ok=False)
    base=root.parent
    paths={'questions':base/globals().get('CORPUS_DIRECTORY','logged-question-candidates-v1')/'questions.private.json',
           'item_audit':base/globals().get('ITEM_AUDIT_DIRECTORY','logged-question-item-audit-v1')/'item_audit.private.json',
           'snapshots':base/globals().get('CALENDAR_DIRECTORY','logged-question-calendar-v1')/'summary_snapshots.private.json'}
    hashes={name:hashlib.sha256(path.read_bytes()).hexdigest() for name,path in paths.items()}
    assert hashes['questions']==json.loads((paths['questions'].parent/'summary.json').read_text())['private_corpus_sha256']
    audit_summary=json.loads((paths['item_audit'].parent/'summary.json').read_text())
    assert hashes['item_audit']==audit_summary['item_audit_sha256']
    assert hashes['questions']==audit_summary['source_questions_sha256']
    calendar_summary=json.loads((paths['snapshots'].parent/'summary.json').read_text())
    assert hashes['snapshots']==calendar_summary['summary_snapshots_sha256']
    assert hashes['questions']==calendar_summary['source_questions_sha256']
    original={e['sample']:e for e in json.loads(paths['questions'].read_text())}
    audits=json.loads(paths['item_audit'].read_text());snapshots=json.loads(paths['snapshots'].read_text())
    selection_kinds=globals().get('SELECTION_KINDS',('PATIENT_CLINICAL',))
    selection_categories=globals().get('SELECTION_CATEGORIES')
    selected=[e for e in audits if e['status']=='ITEM_VALIDATED'
              and e['selection']['kind'] in selection_kinds
              and (selection_categories is None or e['selection']['category'] in selection_categories)
              and e['calendar']['calendar_status']=='WITHIN_RECORDED_EVENT_DATE_RANGE']
    per_kind_limit=globals().get('PER_KIND_LIMIT')
    if per_kind_limit is not None:
        chosen=[];counts=Counter()
        for entry in selected:
            kind=entry['selection']['kind']
            if counts[kind]<per_kind_limit:chosen.append(entry);counts[kind]+=1
        selected=chosen
    assert len(selected)==globals().get('EXPECTED_QUESTIONS',116)
    timelines={}
    for item in selected:
        key=item['calendar']['summary_bound']['snapshot_key']
        if key in timelines:continue
        saved=snapshots[key];row=dict(saved['row'])
        for field in ('generated_at','created_at','updated_at'):
            if row[field] is not None:row[field]=datetime.fromisoformat(row[field])
        assert snapshot_proof(row)==saved['proof']
        timelines[key]=parse_summary(row)
    source=SummarySource(Settings.load())
    async def forbidden(*args,**kwargs):raise AssertionError('No live source read is allowed')
    source.get=forbidden
    results=[];categories=Counter();warnings=Counter()
    for item in selected:
        sample=item['sample'];entry=original[sample];key=item['calendar']['summary_bound']['snapshot_key']
        timeline=timelines[key]
        assert timeline.patient_id==entry['source_row']['patient_id']
        async def frozen_get(patient_id):
            assert patient_id==timeline.patient_id
            return timeline
        source.get=frozen_get
        result={'sample':sample,'category':item['selection']['category'],'task_kind':item['selection']['kind'],
                'original_question_datetime':entry['source_row']['create_time'],
                'original_question_timezone':'UNKNOWN','anchor_basis':'recorded calendar date at 00:00+08:00; engineering convention only',
                'source_question_sha256':entry['question_sha256'],'summary_snapshot_key':key,
                'historical_state_reconstructed':False,'clinician_authorship_verified':False,
                'fixed_knowledge_condition':'EMPTY_NO_NEW_KNOWLEDGE_CALLS_USER_SCOPE'}
        try:
            anchor=item['calendar']['recorded_calendar_date']+'T00:00:00+08:00'
            request=await source.context(timeline.patient_id,anchor)
            request.update(request_id='LOGGED_RETRO_'+sample,doctor_question=entry['source_row']['question'],
                           retrieve_fixed_knowledge=False,timeout_ms=300000,plan_token=None)
            req=BuildRequest.model_validate(request)
            payload=current_input(req)
            assert req.doctor_question==entry['source_row']['question']
            assert req.query_anchor_time.date().isoformat()==item['calendar']['recorded_calendar_date']
            assert req.analysis_scope=='retrospective_summary' and not req.fixed_knowledge and not req.retrieve_fixed_knowledge
            warn='载入不完整' in json.dumps(payload['CURRENT_PATIENT'],ensure_ascii=False)
            warnings['with_incomplete_context_warning' if warn else 'without_incomplete_context_warning']+=1
            result.update(status='PREPARED',request=req.model_dump(mode='json'),
                          request_sha256=hashlib.sha256(req.model_dump_json().encode()).hexdigest(),
                          has_incomplete_context_warning=warn)
            categories[item['selection']['category']]+=1
        except Exception as exc:result.update(status='FAILED',error_type=type(exc).__name__)
        results.append(result)
    write_private(root/'cases.private.json',results)
    write_private(root/'protocol.json',{'candidate_stage':STAGE,'runner_sha256':runner_sha256,
        'source_file_sha256':hashes,'selection':{'kinds':list(selection_kinds),'categories':selection_categories,'per_kind_limit':per_kind_limit,
            'order':'frozen item audit order, no answer-outcome selection','calendar':'within recorded event date range'},
        'original_question_dates_changed':False,'original_question_text_changed':False,
        'anchor_convention':'recorded calendar date 00:00+08:00, not a verified original question timestamp',
        'historical_prediction_validation':False,'knowledge_calls':False,'clinical_validation':False})
    report={'status':'FINISHED','planned_questions':len(selected),'prepared_questions':sum(e['status']=='PREPARED' for e in results),
        'failed_questions':sum(e['status']=='FAILED' for e in results),'categories':dict(categories),
        'task_kinds':dict(Counter(e['task_kind'] for e in results)),
        'context_warning_counts':dict(warnings),'cases_sha256':hashlib.sha256((root/'cases.private.json').read_bytes()).hexdigest(),
        'all_source_hashes_verified':True,'live_source_reads':False,'model_calls':False,'knowledge_calls':False,
        'fixed_knowledge_condition':'EMPTY_NO_NEW_KNOWLEDGE_CALLS_USER_SCOPE','clinical_answers_generated':0,
        'historical_state_reconstructed':False,'g6_questions_completed':0,
        'scope':'date-aligned retrospective engineering request preparation; not contemporaneous state or clinical validation'}
    write_private(root/'summary.json',report);print(json.dumps(report))


asyncio.run(main())
