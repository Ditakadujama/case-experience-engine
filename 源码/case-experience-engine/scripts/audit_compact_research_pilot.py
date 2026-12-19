"""Independently audit the frozen five-arm pilot; emit aggregates only.

Run on the server. Patient text, drafts and provider responses stay private.
No model call, retrieval, knowledge lookup, or modification of original traces.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path


def load(path):
    return json.loads(path.read_text())


def audit(root):
    summary=load(root/'summary.json')
    assert summary['status']=='FINISHED' and summary['arms']==5
    protocol=load(root/'protocol.json')
    assert not protocol['knowledge_calls'] and not protocol['clinician_materials_generated']
    original_context=None;original_fixed=None;results=[]
    for arm in 'ABCDE':
        payload=load(root/(arm+'.input.private.json'))
        result=load(root/(arm+'.result.private.json'))
        assert result['arm']==arm and result['condition']==protocol['conditions'][arm]
        if arm=='A':
            original_context=payload['CURRENT_PATIENT'];original_fixed=payload['FIXED_KNOWLEDGE']
        assert payload['CURRENT_PATIENT']==original_context and payload['FIXED_KNOWLEDGE']==original_fixed
        encoded=json.dumps(payload,ensure_ascii=False,default=str,separators=(',',':'))
        assert len(encoded)==protocol['input_chars'][arm]
        trace=root/'traces'/result['trace_id']
        assert load(trace/'13_final_answer.json')==result
        assert load(trace/'10_final_input.json')==payload
        reasoners=[];guards=[];incomplete=[]
        for path in sorted(trace.glob('model_*.json')):
            record=load(path)
            if 'messages' not in record:continue
            content=record['messages'][1]['content'];sent=json.loads(content)
            assert hashlib.sha256(content.encode()).hexdigest()==record['encoded_input_sha256']
            assert record['input_serialization']=='compact_json'
            assert all(sent[key]==value for key,value in payload.items())
            response=record.get('raw_response',{})
            choices=response.get('choices',[])
            finish=choices[0].get('finish_reason') if choices else None
            if record['stage']=='reasoner':
                reasoners.append(record)
                if finish not in ('stop',None):
                    incomplete.append({'finish_reason':finish,'max_output_tokens':record['max_output_tokens'],
                                       'provider_reported_usage':response.get('usage',{})})
            elif record['stage']=='guard':guards.append(record)
        assert reasoners
        if result['status']=='READY':
            assert result['answer'] and not any(result['final_guard'].values())
            passing=[record for record in guards if record.get('status')=='validated'
                     and not any(record['output'].values())
                     and json.loads(record['messages'][1]['content'])['DRAFT']==result['answer']]
            assert passing and any(record.get('output',{}).get('answer')==result['answer'] for record in reasoners)
        else:
            assert result['answer'] is None
        if incomplete:
            assert result['status']=='FAILED' and not guards
        public={key:result[key] for key in ('arm','condition','status','case_enhanced','elapsed_ms')}
        public.update(reasoner_calls=len(reasoners),guard_calls=len(guards),incomplete_outputs=incomplete)
        results.append(public)
    assert not any(item['case_enhanced'] for item in results)
    assert Counter(item['status'] for item in results)==Counter(summary['statuses'])
    return {'status':'VERIFIED','arms':5,'statuses':summary['statuses'],'results':results,
            'summary_sha256':hashlib.sha256((root/'summary.json').read_bytes()).hexdigest(),
            'protocol_sha256':hashlib.sha256((root/'protocol.json').read_bytes()).hexdigest(),
            'exact_wire_hashes_verified':True,'ready_answers_match_passing_guard_draft':True,
            'failed_partial_answers_published':0,'case_enhanced_answers':0,
            'knowledge_calls':False,'clinician_materials_generated':False,'clinical_validation':False,
            'scope':'one frozen question, five research arms; not the G6 100–200 real-question requirement'}


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('root',type=Path)
    args=parser.parse_args()
    print(json.dumps(audit(args.root),ensure_ascii=False))
