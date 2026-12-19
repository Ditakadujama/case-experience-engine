"""Check frozen original offsets, accepted citations and retained review failures."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

review=Path(REVIEW_ROOT);prepared=Path(PREPARATION_ROOT)
allow_partial=globals().get('ALLOW_PARTIAL',False)
summary_path=review/'summary.json'
summary=json.loads(summary_path.read_text()) if summary_path.is_file() else None
assert allow_partial or (summary is not None and summary['status']=='FINISHED')
expected_files={path.name:hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(prepared.glob('U*.private.json'))}
preparation_summary=json.loads((prepared/'summary.json').read_text())
preparation_digest=hashlib.sha256(json.dumps(expected_files,sort_keys=True).encode()).hexdigest()
if 'prepared_inputs_sha256' in preparation_summary:
    assert preparation_summary['prepared_inputs_sha256']==preparation_digest
counts=Counter();errors=Counter();models=set();files={};rejections=Counter()
statuses=Counter();verdicts=Counter()
for path in sorted(review.glob('U*.private.json')):
    data=path.read_bytes()
    try:
        row=json.loads(data)
    except json.JSONDecodeError:
        if not allow_partial or summary is not None:
            raise
        continue
    parent=prepared/path.name
    assert expected_files[path.name]==row['parent_sha256']
    original=json.loads(parent.read_text())
    documents={doc['id']:doc for doc in original['request']['original_documents']}
    assert documents.keys()==original['bindings'].keys()
    raw={}
    expected_spans=[]
    for identifier,doc in documents.items():
        bind=original['bindings'][identifier]
        assert bind['field']==doc['field']
        text=doc['text']
        sha=hashlib.sha256(text.encode()).hexdigest()
        assert sha==bind['field_sha256']
        key=(str(bind['record_id']),bind['field'],sha)
        raw[key]=text
        for match in re.finditer(r'[^。；\n]+[。；]?',text):
            for start in range(match.start(),match.end(),220):
                end=min(start+220,match.end())
                if text[start:end].strip():
                    expected_spans.append((*key,doc['date'],start,end))
    book={}
    assert len(row['requests'])==len(row['responses'])
    source_context=original['request'].get('source_context')
    partition_spans=[]
    for request in row['requests']:
        assert request['clauses']==original['request']['clauses']
        assert request.get('source_context')==source_context
        for span in request['original_spans']:
            bind=row['source_span_bindings'][span['id']]
            assert span['field']==bind['field']
            partition_spans.append((str(bind['record_id']),bind['field'],bind['field_sha256'],
                                    span['date'],bind['source_start'],bind['source_end']))
    assert partition_spans==expected_spans
    counts['frozen_documents_checked']+=len(documents)
    counts['frozen_spans_covered_in_partitions']+=len(expected_spans)
    requests=[*row['requests'],*[call['request'] for call in row.get('combined_reviews',[])]]
    for request in requests:
        for span in request['original_spans']:
            bind=row['source_span_bindings'][span['id']]
            text=raw[(str(bind['record_id']),bind['field'],bind['field_sha256'])]
            counts['source_spans_checked']+=1
            errors['source_offset_or_version']+=bool(text[bind['source_start']:bind['source_end']]!=span['text']
                or hashlib.sha256(text.encode()).hexdigest()!=bind['field_sha256'])
            if span['id'] in book and book[span['id']]!=span:errors['ambiguous_span_id']+=1
            book[span['id']]=span
    calls=[*zip(row['requests'],row['responses']),
           *((call['request'],call) for call in row.get('combined_reviews',[]))]
    for request,call in calls:
        if isinstance(call.get('model'),str):models.add(call['model'])
        if call.get('error_type'):
            rejections[call['error_type']]+=1
            counts['rejected_or_failed_calls_retained']+=1
            continue
        allowed={span['id'] for span in request['original_spans']}
        expected={clause['id'] for clause in request['clauses']}
        judged=call['output']['clauses']
        if len(judged)!=len(expected) or {clause['id'] for clause in judged}!=expected:
            errors['accepted_incomplete_clause_matrix']+=1
        for clause in judged:
            counts['accepted_citation_ids_checked']+=len(clause['span_ids'])
            errors['accepted_citation_outside_frozen_input']+=len(set(clause['span_ids'])-allowed)
            if clause['verdict'] not in {'SUPPORTED','PARTIAL','CONTRADICTED','NOT_FOUND'} or (
                    bool(clause['span_ids'])!=(clause['verdict']!='NOT_FOUND')):
                errors['accepted_invalid_verdict_or_citations']+=1
        counts['accepted_model_calls']+=1
    assert set(book)==set(row['source_span_bindings'])
    assert [item['clause_id'] for item in row['clause_outcomes']]==[
        clause['id'] for clause in original['request']['clauses']]
    outcomes=Counter(item['status'] for item in row['clause_outcomes'])
    for item in row['clause_outcomes']:
        identifier=item['clause_id']
        recorded=[clause for call in row['responses'] if not call.get('error_type')
                  for clause in call['output']['clauses'] if clause['id']==identifier]
        assert item['partition_judgments']==recorded
        if item['status']=='SUPPORTED':
            assert not any(call.get('error_type') for call in row['responses'])
            assert not any(clause['verdict']=='CONTRADICTED' for clause in recorded)
            combined=[call for call in row.get('combined_reviews',[])
                      if call['clause_id']==identifier and not call.get('error_type')]
            assert any(clause['verdict']=='SUPPORTED' for clause in recorded) or any(
                call['output']['clauses'][0]['verdict']=='SUPPORTED' for call in combined)
    assert outcomes==Counter(row['result']['clause_verdicts'])
    assert (row['result']['status']=='MODEL_SUPPORT_ALL')==(
        outcomes['SUPPORTED']==len(row['clause_outcomes']))
    statuses[row['result']['status']]+=1
    verdicts.update(outcomes)
    files[path.name]=hashlib.sha256(data).hexdigest()
    counts['review_units']+=1
if summary is not None and summary['status']=='FINISHED':
    assert files.keys()==expected_files.keys()
    assert statuses==Counter(summary['unit_statuses'])
    assert verdicts==Counter(summary['clause_verdicts'])
errors={key:value for key,value in errors.items() if value}
result={'status':('OK' if summary is not None else 'OK_PARTIAL') if not errors else 'FAILED',
        'counts':dict(counts),'errors':errors,'prepared_units':len(expected_files),
        'unit_statuses':dict(statuses),'clause_verdicts':dict(verdicts),
        'rejected_call_error_types':dict(rejections),'models':sorted(models),
        'runner_sha256':hashlib.sha256((review/'run.py').read_bytes()).hexdigest(),
        'preparation_runner_sha256':hashlib.sha256((prepared/'run.py').read_bytes()).hexdigest()
            if (prepared/'run.py').is_file() else None,
        'prepared_inputs_sha256':preparation_digest,
        'result_file_sha256':files,'review_summary':summary,
        'scope':'literal frozen source positions and accepted model citations; no clinical acceptance or first-availability proof'}
print(json.dumps(result))
