"""Count distinct, source-bound slices retained in actual server replay traces."""
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
from case_experience.engine import SLICE_GOALS,validate_slice
from case_experience.models import EvidenceSlice,SourceRef,Timeline
from case_experience.temporal import split


def read(path):
    return json.loads(path.read_text())


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def saved_calls(trace):
    for path in sorted(trace.glob('model_evidence_*.json')):
        record=read(path)
        if record.get('status')!='validated' or 'messages' not in record:
            continue
        wire=record['messages'][1]['content']
        if record.get('encoded_input_sha256') and record['encoded_input_sha256']!=hashlib.sha256(wire.encode()).hexdigest():
            continue
        data=json.loads(wire)
        yield data,record['output']['cases']


def retained_slice(item,timeline,question,calls):
    if timeline.dataset!='clinical' or timeline.patient_id==question['query_patient_id']:
        return 'INELIGIBLE_PATIENT',None
    if timeline.provenance_kind!='retrospective_summary' or not timeline.raw_source_snapshot:
        return 'NO_RETAINED_SUMMARY_SNAPSHOT',None
    for data,outputs in calls:
        if data.get('USER_REQUEST')!=question['doctor_question']:
            continue
        payload=next((p for p in data['cases'] if p['case_id']==item.case_id),None)
        model=next((p for p in outputs if p['case_id']==item.case_id),None)
        if not payload or not model:
            continue
        output=EvidenceSlice.model_validate(model)
        if output.model_dump(exclude={'limitations'})!=item.model_dump(exclude={'limitations'}):
            continue
        if item.limitations[:len(output.limitations)]!=output.limitations:
            continue
        anchor=datetime.fromisoformat(payload['anchor_time'])
        past,future=split(timeline,anchor,allow_retrospective=True)
        for group,allowed in [('past_state',past),('future_events',future)]:
            by_id={event.event_id:event for event in allowed}
            for event in payload[group]:
                source=by_id.get(event['event_id'])
                if source is None or event['text'] not in source.text:
                    return 'EVENT_OR_TIME_MISMATCH',None
                refs=[SourceRef.model_validate(ref) for ref in event['source_refs']]
                if not refs or any(ref not in source.source_refs for ref in refs):
                    return 'SOURCE_REFERENCE_MISMATCH',None
        validate_slice(item,payload,set(data['plan']['case_goals']))
        key=digest([question['doctor_question'],question['query_patient_id'],question['query_anchor_time'],
                    timeline.patient_id,anchor.isoformat()])
        return 'SUMMARY_SOURCE_BOUND',key
    return 'NO_MATCHING_VALIDATED_MODEL_CALL',None


def main():
    os.umask(0o077)
    root=Path(OUTPUT)
    root.mkdir(mode=0o700,exist_ok=False)
    candidates=sorted(root.parent.rglob('05_case_evidence.json'))
    stats=Counter()
    groups=set()
    details=[]
    for path in candidates:
        trace=path.parent
        slices=read(path)
        if not isinstance(slices,list) or not slices:
            stats['empty_or_skipped_checkpoints']+=1
            continue
        stats['nonempty_checkpoints']+=1
        stats['retained_slice_rows']+=len(slices)
        try:
            question=read(trace/'00_question.json')
            timeline_rows=read(trace/'raw_timelines.json')
            timelines={row['case_id']:row for row in timeline_rows}
            calls=list(saved_calls(trace))
        except (OSError,ValueError,TypeError,KeyError):
            stats['checkpoint_source_or_call_records_missing']+=len(slices)
            continue
        for raw in slices:
            try:
                item=EvidenceSlice.model_validate(raw)
                timeline=Timeline.model_validate(timelines[item.case_id])
                status,key=retained_slice(item,timeline,question,calls)
            except Exception as exc:
                status='REJECTED_'+type(exc).__name__
                key=None
            stats[status]+=1
            if key:
                groups.add(key)
                stats['accepted_claim_rows']+=sum(len(getattr(item,field)) for field in SLICE_GOALS)
            details.append({'trace':str(trace),'status':status,'case_query_anchor_hash':key,
                            'slice_file_sha256':hashlib.sha256(path.read_bytes()).hexdigest()})
    private=root/'details.private.json'
    private.write_text(json.dumps(details,indent=2)+'\n')
    report={'status':'VERIFIED','checkpoint_files':len(candidates),'counts':dict(stats),
            'distinct_summary_source_bound_case_query_anchors':len(groups),
            'details_sha256':hashlib.sha256(private.read_bytes()).hexdigest(),
            'original_record_semantics_verified':False,'clinical_validation':False,
            'model_calls':False,'scope':'retained traces under the remediation root and saved cumulative summary source proof'}
    (root/'summary.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))


if __name__=='__main__':
    main()
