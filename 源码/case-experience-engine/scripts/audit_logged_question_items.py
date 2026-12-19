"""Independently validate each existing screening item, with no model retries.

Failed batch records remain failed. This item-level audit never weakens a field
constraint or repairs a quote; it records invalid individual items explicitly.
"""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel,ConfigDict,Field,ValidationError


class Selection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sample:str
    kind:Literal['PATIENT_CLINICAL','GENERAL_MEDICAL','EXTRACTION_OR_DOCUMENT_TASK',
                 'TECHNICAL_OR_NONCLINICAL','UNCERTAIN']
    category:Literal['SUMMARY','DIAGNOSIS','RISK','TREATMENT','NURSING','MDT','PREDICTION','FACT_QUERY','OTHER','UNCERTAIN']
    evidence_quote:str=Field(min_length=1,max_length=120)


def main():
    os.umask(0o077)
    base=Path('/data/.ce-remediation-20261111')
    original=base/globals().get('SCREEN_DIRECTORY','logged-question-screen-v1')
    recheck_name=globals().get('RECHECK_DIRECTORY','logged-question-screen-recheck-v1')
    recheck=base/recheck_name if recheck_name else None
    assert json.loads((original/'summary.json').read_text())['status']=='FINISHED'
    if recheck:
        assert json.loads((recheck/'summary.json').read_text())['status']=='FINISHED'
    source=base/globals().get('CORPUS_DIRECTORY','logged-question-candidates-v1')/'questions.private.json'
    protocol=json.loads((original/'protocol.json').read_text())
    assert hashlib.sha256(source.read_bytes()).hexdigest()==protocol['source_sha256']
    entries=json.loads(source.read_text());by_sample={e['sample']:e for e in entries}
    calendar_path=base/globals().get('CALENDAR_DIRECTORY','logged-question-calendar-v1')/'question_bounds.private.json'
    assert json.loads((calendar_path.parent/'summary.json').read_text())['source_questions_sha256']==protocol['source_sha256']
    calendar={e['sample']:e for e in json.loads(calendar_path.read_text())}
    selected=set(protocol.get('selected_samples',by_sample))
    assert selected<=set(by_sample) and len(selected)==protocol['targets']
    results={};recovered=0;failures=Counter();batch_statuses=Counter()
    for path in sorted(original.glob('batch_*.json')):
        first=json.loads(path.read_text());was_failed=first['status']=='FAILED'
        result=json.loads((recheck/path.name).read_text()) if was_failed and recheck else first
        trace=(recheck if was_failed and recheck else original)/'traces'/result['trace_id']
        batch_statuses['first_failed' if was_failed else 'first_validated']+=1
        if was_failed and recheck and result['status']=='FAILED':batch_statuses['correction_failed']+=1
        records=json.loads((trace/'source_records.json').read_text())
        expected={e['sample']:e for e in records}
        assert all(e==by_sample[e['sample']] for e in records)
        if result['status']=='VALIDATED':
            rows=json.loads((trace/'validated_screen.json').read_text())['selections']
        else:
            calls=[json.loads(f.read_text()) for f in trace.glob('model_question_screen_*.json')]
            calls=[c for c in calls if 'messages' in c]
            assert len(calls)==1
            call=calls[0];wire=call['messages'][1]['content']
            assert hashlib.sha256(wire.encode()).hexdigest()==call['encoded_input_sha256']
            assert json.loads(wire)['questions']==[{'sample':e['sample'],'question':e['source_row']['question']} for e in records]
            choice=call['raw_response']['choices'][0]
            assert choice['finish_reason']=='stop'
            payload=json.loads(choice['message']['content'])
            assert isinstance(payload,dict) and set(payload)=={'selections'} and isinstance(payload['selections'],list)
            rows=payload['selections']
        counts=Counter(row.get('sample') for row in rows if isinstance(row,dict))
        assert set(counts)==set(expected) and len(rows)==len(expected)
        for row in rows:
            sample=row['sample'];assert sample not in results
            item={'sample':sample,'source_row_sha256':expected[sample]['source_row_sha256'],
                  'source_trace_id':result['trace_id'],'original_batch_failed':was_failed,'calendar':calendar[sample]}
            try:
                assert counts[sample]==1
                selection=Selection.model_validate(row)
                if selection.evidence_quote not in expected[sample]['source_row']['question']:
                    raise ValueError('QUOTE_NOT_LITERAL')
                item.update(status='ITEM_VALIDATED',selection=selection.model_dump())
                recovered+=int(was_failed)
            except (ValidationError,ValueError,AssertionError) as exc:
                item.update(status='ITEM_FAILED',error_type=type(exc).__name__,selection=None)
                failures[type(exc).__name__]+=1
            results[sample]=item
    assert set(results)==selected
    cross=Counter();categories=Counter()
    for item in results.values():
        kind=item['selection']['kind'] if item['selection'] else 'SCREEN_FAILED'
        cal=item['calendar']['calendar_status'];cross[(kind,cal)]+=1
        if kind=='PATIENT_CLINICAL' and cal=='WITHIN_RECORDED_EVENT_DATE_RANGE':categories[item['selection']['category']]+=1
    root=Path(OUTPUT);root.mkdir(mode=0o700,exist_ok=False)
    p=root/'item_audit.private.json';p.write_text(json.dumps(list(results.values()),ensure_ascii=False,indent=2)+'\n');p.chmod(0o600)
    report={'status':'VERIFIED','questions':len(selected),'original_batch_validated_questions':len(selected)-sum(e['original_batch_failed'] for e in results.values()),
        'failed_batch_questions_independently_item_validated':recovered,
        'item_validated_questions':len(selected)-sum(failures.values()),'item_failed_questions':sum(failures.values()),
        'item_failure_types':dict(failures),'original_failed_batches_preserved':batch_statuses['first_failed'],'corrective_failed_batches_preserved':batch_statuses['correction_failed'],
        'cross_counts':[{'model_kind':kind,'calendar_status':cal,'count':count} for (kind,cal),count in sorted(cross.items())],
        'within_range_patient_question_categories':dict(categories),
        'item_audit_sha256':hashlib.sha256(p.read_bytes()).hexdigest(),
        'source_questions_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
        'field_constraints_relaxed':False,'question_or_quote_text_modified':False,'additional_model_calls':False,
        'clinical_validation':False,'g6_questions_completed':0,'scope':'independent per-item structure and literal-reference audit; not clinical suitability validation'}
    p=root/'summary.json';p.write_text(json.dumps(report,indent=2)+'\n');p.chmod(0o600)
    print(json.dumps(report))


if __name__=='__main__':main()
