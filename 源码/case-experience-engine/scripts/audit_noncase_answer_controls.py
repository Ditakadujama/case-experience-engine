"""Verify paired ordinary answers and report any recall in automatic mode."""
from collections import Counter
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_text())


def audit(root):
    protocol=read(root/'protocol.json')
    corpus=root.parent/'logged-noncase-contexts-v2/cases.private.json'
    assert hashlib.sha256(corpus.read_bytes()).hexdigest()==protocol['input_sha256'][str(corpus)]
    entries=read(corpus)
    assert len(entries)==protocol['noncase_questions']==15
    counters=Counter()
    kinds=Counter()
    for entry in entries:
        sample=entry['sample']
        paths={variant:root/(sample+'_'+variant) for variant in ('AUTO','OFF')}
        if not all((p/'result.json').is_file() for p in paths.values()):
            continue
        counters['paired_questions']+=1
        kinds[entry['task_kind']]+=1
        pair={}
        for variant,path in paths.items():
            recorded=read(path/'result.json')
            request=read(path/'request.json')
            assert recorded['kind']==entry['task_kind'] and recorded['sample']==sample
            assert request['use_case']==recorded['use_case']==(variant=='AUTO')
            assert all(request[key]==value for key,value in entry['request'].items()
                       if key not in {'request_id','plan_token','use_case'})
            if recorded.get('error_type'):
                counters[variant+'_runner_errors']+=1
                continue
            answer=read(path/'answer.private.json')
            trace=root/'traces'/answer['trace_id']
            assert answer==read(trace/'answer_response.json')
            assert answer['status']==recorded['answer_status']
            assert answer['experience']['status']==recorded['build_status']
            assert read(trace/'09_fixed_knowledge.json')==[]
            final=read(trace/'10_final_input.json')
            assert final['CURRENT_PATIENT']==request['current_patient_key_context']
            assert final['USER_REQUEST']==request['doctor_question']
            assert final['FIXED_KNOWLEDGE']==[]
            recalled=(trace/'matcher_recall_request.json').is_file()
            supplied='CASE_EXPERIENCE' in final
            assert supplied==recorded['enhanced']
            if variant=='OFF':
                assert not recalled and not supplied and answer['experience']['status']=='NOT_NEEDED'
            if recalled:counters[variant+'_recall_attempted']+=1
            if supplied:counters[variant+'_case_supplied']+=1
            counters[variant+'_'+answer['status']]+=1
            if answer['status']=='READY':
                guard_name='12_guard_after_correction.json' if answer.get('corrected') else '12_guard.json'
                assert not any(read(trace/guard_name).values())
                assert read(trace/'13_final_answer.json')['answer']==answer['answer'] and answer['answer']
            else:
                assert answer['answer'] is None
            pair[variant]=final
        if set(pair)=={'AUTO','OFF'}:
            counters['pairs_with_identical_final_input']+=pair['AUTO']==pair['OFF']
    return {'status':'VERIFIED_COMPLETED_PAIRS','planned_questions':len(entries),'counts':dict(counters),
            'paired_kinds':dict(kinds),'clinical_quality_scored':False,
            'scope':'actual final inputs, recall decision and guarded publication for completed non-case pairs'}


print(json.dumps(audit(Path(REPLAY_ROOT))))
