"""Independently check finalized replay questions and answer publication gates."""
from collections import Counter
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_text())


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,default=str,separators=(',',':')).encode()).hexdigest()


def audit(root):
    counts=Counter()
    protocol=read(root/'protocol.json')
    corpus=root.parent/protocol.get('corpus_directory','logged-question-contexts-v1')/'cases.private.json'
    assert hashlib.sha256(corpus.read_bytes()).hexdigest()==protocol['source_cases_sha256']
    expected={e['sample']:e for e in read(corpus)}
    completed=list(root.glob('L[QP]*/question_result.json'))
    partial=globals().get('ALLOW_PARTIAL',False)
    directories=sorted(p.parent for p in root.glob('L[QP]*/arm_manifest.private.json')) if partial else [p.parent for p in completed]
    for directory in directories:
        question_path=directory/'question_result.json'
        question=read(question_path) if question_path.exists() else None
        sample=directory.name
        assert read(directory/'request.private.json')==expected[sample]
        if question is not None:
            assert question['sample']==sample and question['status']=='FINISHED'
        manifest=read(directory/'arm_manifest.private.json')
        inputs={arm:read(directory/(arm+'_input.private.json')) for arm in 'ABCDE'}
        statuses=Counter()
        for arm,payload in inputs.items():
            result_path=directory/(arm+'_result.private.json')
            if partial and not result_path.exists():
                continue
            assert payload['CURRENT_PATIENT']==inputs['A']['CURRENT_PATIENT']
            assert payload['FIXED_KNOWLEDGE']==[]
            result=read(result_path)
            assert result['arm']==arm and result['condition']==manifest['conditions'][arm]
            assert digest(payload)==result['input_sha256']==manifest['input_sha256'][arm]
            status=result['status']
            statuses[status]+=1
            counts[status]+=1
            if status=='NOT_RUN':
                assert arm=='E' and not manifest['wrong_future_mapping'] and result['answer'] is None
                continue
            trace=root/'traces'/result['trace_id']
            assert read(trace/'10_final_input.json')==payload
            assert read(trace/'13_final_answer.json')==result
            assert read(trace/'00_question.json')==expected[sample]['request']
            calls=[read(p) for p in trace.glob('model_*.json')]
            for call in calls:
                if 'messages' not in call:
                    continue
                wire=call['messages'][1]['content']
                assert hashlib.sha256(wire.encode()).hexdigest()==call['encoded_input_sha256']
                sent=json.loads(wire)
                assert all(sent[key]==value for key,value in payload.items())
                counts['saved_model_inputs_verified']+=1
            if status in {'READY','UNVERIFIED'}:
                corrected=result['corrected']
                guard=read(trace/('12_guard_after_correction.json' if corrected else '12_guard.json'))
                assert guard==result['guard']
                assert (not any(guard.values()))==(status=='READY')
                if status=='READY':
                    draft=read(trace/('11_corrected_answer.json' if corrected else '11_draft_answer.json'))
                    assert result['answer']==draft['answer'] and result['answer']
            if status!='READY':
                assert result['answer'] is None and not result['case_enhanced']
            assert result['case_enhanced']==(status=='READY' and arm=='C' and result['condition']=='CASE_BUNDLE')
            counts['case_enhanced_answers']+=result['case_enhanced']
        if question is not None:
            assert dict(statuses)==question['arm_statuses']
    return {'status':'VERIFIED','audited_questions':len(completed),'planned_questions':len(expected),
            'counts':dict(counts),'clinical_validation':False}


print(json.dumps(audit(Path(REPLAY_ROOT))))
