"""Check five frozen preflight failures against advertised model context capacity."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
import httpx
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.models import AnswerDraft,Guard
from case_experience.provider import Models
from case_experience.run_manifest import write_private


def read(path):
    return json.loads(path.read_text())


async def main():
    os.umask(0o077)
    os.chdir('/data/case-experience-engine')
    root=Path(__file__).resolve().parent
    parent=root.parent/'logged-prediction-controls-v1'
    selected=[('LP002','B'),('LP002','E'),('LP007','B'),('LP007','D'),('LP007','E')]
    selected=globals().get('SELECTED_CASES',selected)
    old=Settings.load()
    settings=old.model_copy(update={'runs_dir':root/'traces','concurrency':1,'max_input_chars':320000,
                                   'answer_timeout_ms':globals().get('ANSWER_TIMEOUT_MS',old.answer_timeout_ms),
                                   'http_timeout_seconds':globals().get('HTTP_TIMEOUT_SECONDS',old.http_timeout_seconds)})
    prepared=[]
    for sample,arm in selected:
        folder=parent/sample
        source=folder/(arm+'_result.private.json')
        original=read(source)
        payload_path=folder/(arm+'_input.private.json')
        payload=read(payload_path)
        wire=json.dumps(payload,ensure_ascii=False,default=str,separators=(',',':'))
        assert original['status']=='FAILED' and original['error_type']=='ServiceError' and original['failure_stage']=='reasoner'
        assert old.max_input_chars<len(wire)<settings.max_input_chars
        assert hashlib.sha256(wire.encode()).hexdigest()==original['input_sha256']
        assert not list((parent/'traces'/original['trace_id']).glob('model_*.json'))
        prepared.append((sample,arm,payload,source,hashlib.sha256(source.read_bytes()).hexdigest()))
    write_private(root/'protocol.json',{'selection':selected,'old_input_char_limit':old.max_input_chars,
        'new_input_char_limit':settings.max_input_chars,'advertised_max_model_len_tokens':262144,
        'old_answer_timeout_ms':old.answer_timeout_ms,
        'old_http_timeout_seconds':old.http_timeout_seconds,'http_timeout_seconds':settings.http_timeout_seconds,
        'candidate_stage':STAGE,'concurrency':1,'answer_timeout_ms':settings.answer_timeout_ms,
        'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                    'scope':'selected frozen oversized controls, no source selection or upstream replay','knowledge_calls':False})
    results=[]
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=Models(settings,http)
        for sample,arm,payload,source,original_sha in prepared:
            trace=Trace(settings.runs_dir,sample+'_CONTEXT_'+arm,settings)
            trace.save('10_final_input',payload)
            result={'sample':sample,'arm':arm,'status':'FAILED','trace_id':trace.trace_id,'answer':None,'corrected':False}
            stage='reasoner'
            try:
                async with asyncio.timeout(settings.answer_timeout_ms/1000):
                    draft=await models.call('reasoner',payload,AnswerDraft,trace,reasoner=True,compact_json=True)
                    trace.save('11_draft_answer',draft)
                    stage='guard'
                    guard=await models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                    trace.save('12_guard',guard)
                    if not guard.passed():
                        result['corrected']=True
                        stage='reasoner_correction'
                        draft=await models.call('reasoner',{**payload,'DRAFT':draft.answer,'GUARD_ERRORS':guard.model_dump()},AnswerDraft,trace,reasoner=True,compact_json=True)
                        trace.save('11_corrected_answer',draft)
                        stage='guard_correction'
                        guard=await models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                        trace.save('12_guard_after_correction',guard)
                result.update(status='READY' if guard.passed() else 'UNVERIFIED',answer=draft.answer if guard.passed() else None)
            except Exception as exc:
                result.update(error_type=type(exc).__name__,failure_stage=stage)
            assert hashlib.sha256(source.read_bytes()).hexdigest()==original_sha
            trace.save('13_final_answer',result)
            write_private(root/(sample+'_'+arm+'.result.private.json'),result)
            results.append(result)
            report={'status':'RUNNING','planned':len(selected),'completed':len(results),
                    'statuses':dict(Counter(x['status'] for x in results)),'clinical_validation':False,'knowledge_calls':False}
            write_private(root/'summary.json',report)
    report['status']='FINISHED'
    write_private(root/'summary.json',report)


if __name__=='__main__':
    asyncio.run(main())
