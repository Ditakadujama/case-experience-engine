"""Recheck the first ten questions' three frozen length failures, once each.

No original result overwrite, new retrieval or knowledge lookup. This component
experiment is sequential and is not a replay of all five study conditions or a
clinical performance comparison. The main 116-question run is unchanged.
"""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0,STAGE+'/src')
import httpx
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.models import AnswerDraft,Guard
from case_experience.provider import Models
from case_experience.run_manifest import write_private


def read(path):return json.loads(path.read_text())


async def main():
    os.umask(0o077);os.chdir('/data/case-experience-engine')
    root=Path(__file__).resolve().parent;original=root.parent/'logged-question-replay-v1'
    source=root.parent/'logged-question-contexts-v1/cases.private.json'
    assert hashlib.sha256(source.read_bytes()).hexdigest()==read(source.parent/'summary.json')['cases_sha256']
    first=read(source)[:10];assert all((original/e['sample']/'question_result.json').exists() for e in first)
    prepared=[]
    for entry in first:
        folder=original/entry['sample']
        for path in sorted(folder.glob('?_result.private.json')):
            result=read(path)
            if result['status']!='FAILED':continue
            assert result['failure_stage']=='reasoner'
            trace=original/'traces'/result['trace_id']
            calls=[read(p) for p in trace.glob('model_reasoner_*.json')]
            calls=[call for call in calls if 'messages' in call]
            assert len(calls)==1 and calls[0]['raw_response']['choices'][0]['finish_reason']=='length'
            call=calls[0];payload=read(folder/(result['arm']+'_input.private.json'))
            wire=json.dumps(payload,ensure_ascii=False,default=str,separators=(',',':'))
            assert wire==call['messages'][1]['content']
            assert hashlib.sha256(wire.encode()).hexdigest()==result['input_sha256']
            prepared.append({'sample':entry['sample'],'arm':result['arm'],'payload':payload,
                'original_result_path':str(path),'original_result_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                'old_output_limit':call['max_output_tokens'],'old_system_prompt':call['messages'][0]['content']})
    assert len(prepared)==3
    settings=Settings.load().model_copy(update={'runs_dir':root/'traces','concurrency':1})
    effective=min(settings.max_output_tokens,settings.reasoner_output_tokens)
    assert effective>2600
    write_private(root/'protocol.json',{'selected_cases':[{'sample':p['sample'],'arm':p['arm'],
        'original_result_sha256':p['original_result_sha256']} for p in prepared],
        'selection':'all three failed answer arms in the first ten frozen questions; selected before recheck generation',
        'candidate_stage':STAGE,'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'old_output_limit':2600,'new_effective_output_limit':effective,'new_configured_output_limit':settings.reasoner_output_tokens,
        'global_output_limit':settings.max_output_tokens,'answer_timeout_ms':settings.answer_timeout_ms,
        'concurrency':1,'main_run_version_changed':False,'knowledge_calls':False,
        'clinical_validation':False,'scope':'single-arm frozen component recheck; no timed performance comparison with main batch'})
    results=[]
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=Models(settings,http)
        for item in prepared:
            trace=Trace(settings.runs_dir,item['sample']+'_BUDGET_'+item['arm'],settings)
            payload=item['payload'];trace.save('10_final_input',payload)
            trace.save('original_failed_attempt',{k:v for k,v in item.items() if k not in {'payload','old_system_prompt'}})
            result={'sample':item['sample'],'arm':item['arm'],'status':'FAILED','draft_completed':False,
                    'answer':None,'corrected':False,'case_enhanced':False,'trace_id':trace.trace_id}
            started=perf_counter();stage='reasoner'
            try:
                async with asyncio.timeout(settings.answer_timeout_ms/1000):
                    draft=await models.call('reasoner',payload,AnswerDraft,trace,reasoner=True,compact_json=True)
                    result['draft_completed']=True;trace.save('11_draft_answer',draft);stage='guard'
                    guard=await models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                    trace.save('12_guard',guard)
                    if not guard.passed():
                        result['corrected']=True;stage='reasoner_correction'
                        draft=await models.call('reasoner',{**payload,'DRAFT':draft.answer,'GUARD_ERRORS':guard.model_dump()},AnswerDraft,trace,reasoner=True,compact_json=True)
                        trace.save('11_corrected_answer',draft);stage='guard_correction'
                        guard=await models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                        trace.save('12_guard_after_correction',guard)
                result.update(status='READY' if guard.passed() else 'UNVERIFIED',
                              answer=draft.answer if guard.passed() else None,final_guard=guard.model_dump())
            except Exception as exc:result.update(error_type=type(exc).__name__,failure_stage=stage)
            for path in trace.path.glob('model_reasoner_*.json'):
                call=read(path)
                if 'messages' not in call:continue
                assert call['messages'][0]['content']==item['old_system_prompt']
                sent=json.loads(call['messages'][1]['content'])
                assert all(sent[key]==value for key,value in payload.items())
                assert call['max_output_tokens']==effective
            assert hashlib.sha256(Path(item['original_result_path']).read_bytes()).hexdigest()==item['original_result_sha256']
            result['elapsed_ms']=round((perf_counter()-started)*1000,3)
            trace.save('13_final_answer',result);write_private(root/(item['sample']+'_'+item['arm']+'.result.private.json'),result)
            public={k:v for k,v in result.items() if k not in {'answer','trace_id'}}
            results.append(public);print(json.dumps(public),flush=True)
    report={'status':'FINISHED','planned_arms':3,'completed_arms':len(results),
        'statuses':dict(Counter(r['status'] for r in results)),
        'complete_initial_drafts':sum(r['draft_completed'] for r in results),'results':results,
        'original_failures_retained':True,'main_run_version_changed':False,'case_enhanced_answers':0,
        'knowledge_calls':False,'clinical_validation':False,'g6_acceptance':'NOT_ESTABLISHED'}
    write_private(root/'summary.json',report);print(json.dumps(report),flush=True)


asyncio.run(main())
