"""Validate completed answer outputs and final guard gates across a frozen cohort."""
from collections import Counter
import json
from pathlib import Path
import re

root=Path(REPLAY_ROOT)
counts=Counter()
guard_flags=Counter()
errors=Counter()
cohort=json.loads(Path('/data/.ce-remediation-20261111/frozen-recall-ablation-v2/cohort.private.json').read_text())
expected={row['sample'] for row in cohort['queries']}
protocol_path=root/'protocol.json'
if protocol_path.is_file():
    selected=json.loads(protocol_path.read_text()).get('selected_samples')
    if selected is not None:
        assert selected and len(selected)==len(set(selected)) and set(selected)<=expected
        expected=set(selected)
revision=re.search(r'-v(\d+)$',root.name)[1]
partial=bool(globals().get('ALLOW_PARTIAL',False))
files=sorted(root.glob('Q*.result.json'))
seen=set()
for path in files:
    checkpoint=json.loads(path.read_text())
    sample=checkpoint['sample']
    if sample in seen:errors['duplicate_query_checkpoint']+=1
    seen.add(sample)
    identifier=checkpoint.get('trace_id')
    if identifier and Path(identifier).name==identifier:
        traces=[root/'traces'/identifier] if (root/'traces'/identifier).is_dir() else []
    else:
        traces=list((root/'traces').glob(f'FROZEN_V{revision}_'+sample+'_*'))
    if len(traces)!=1:
        errors['missing_or_duplicate_trace']+=1
        continue
    trace=traces[0]
    def read(name):
        return json.loads((trace/(name+'.json')).read_text())
    output=read('answer_response')
    original=read('00_original_question')
    current=read('00_question')
    counts[output['status']]+=1
    if not (original['request_id']==current['request_id']==output['request_id']):
        errors['request_identity_changed']+=1
    if original['query_patient_id']!=current['query_patient_id']:
        errors['current_patient_changed']+=1
    if original['query_anchor_time']!=current['query_anchor_time']:
        errors['effective_anchor_changed']+=1
    case_supplied=False
    if (trace/'10_final_input.json').is_file():
        final=read('10_final_input')
        counts['final_inputs']+=1
        if final['CURRENT_PATIENT']!=current['current_patient_key_context']:
            errors['final_current_context_changed']+=1
        if final['QUERY_ANCHOR_TIME']!=current['query_anchor_time']:
            errors['final_anchor_changed']+=1
        if 'CASE_EXPERIENCE' in final:
            case_supplied=True
            counts['case_supplied_to_final']+=1
            if output['experience']['status']!='READY' or not output['experience']['case_useful']:
                errors['unavailable_case_supplied']+=1
            bundle=final['CASE_EXPERIENCE']
            units=bundle.get('case_evidence_units',[])
            used_cases={unit['case_id'] for unit in units}
            timelines={row['case_id']:row for row in read('raw_timelines')}
            if used_cases-set(timelines):errors['case_timeline_missing']+=1
            patient_keys={timelines[key]['patient_id'] for key in used_cases if key in timelines}
            excluded={current['query_patient_id'],*current.get('excluded_patient_ids',[])}
            if patient_keys&excluded:errors['excluded_patient_used']+=1
            if current.get('experience_recall_mode','strict')=='strict' and len(patient_keys)<3:
                errors['fewer_than_three_source_patient_keys']+=1
            if int(revision)>=8:
                for unit in units:
                    if any(source.get('verification_status')=='summary_only'
                           for event in unit['events'] for source in event['source_refs']):
                        if unit.get('source_support',{}).get('original_fact_support')!='UNVERIFIED':
                            errors['summary_fact_missing_original_support_qualification']+=1
    guard_path=trace/'12_guard_after_correction.json'
    if output.get('corrected') and output['status']=='READY' and not guard_path.is_file():
        errors['corrected_answer_missing_new_guard']+=1
    if not guard_path.is_file():guard_path=trace/'12_guard.json'
    guard=json.loads(guard_path.read_text()) if guard_path.is_file() else None
    if guard is not None and guard.get('skipped') is not True:
        guard_flags.update(key for key,value in guard.items() if value is True)
    elif guard is not None:
        counts['guard_skipped_after_failure']+=1
    if output['status']=='READY':
        if not guard or any(guard.values()) or not output.get('answer'):
            errors['ready_without_guard_pass']+=1
        elif read('13_final_answer')['answer']!=output['answer']:
            errors['final_answer_differs_from_checked_draft']+=1
        else:
            counts['ready_answer_gate_verified']+=1
            counts['published_case_enhanced_answers' if case_supplied else 'published_without_case']+=1
    elif output.get('answer'):
        errors['unverified_answer_exposed']+=1
    else:counts['nonready_answer_withheld']+=1
if seen-expected:errors['unexpected_cohort_member']+=1
if not partial and seen!=expected:errors['cohort_membership_incomplete']+=1
print(json.dumps({'status':('OK_PARTIAL' if partial and seen!=expected else 'OK') if not errors else 'FAILED',
    'queries':len(files),'expected_queries':len(expected),'counts':dict(counts),
    'final_guard_flags':dict(guard_flags),'errors':dict(errors),'scope':'actual completed outputs, context identity, guard verdict and case inclusion checks'},indent=2))
