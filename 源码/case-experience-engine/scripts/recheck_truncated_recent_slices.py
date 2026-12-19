"""Recheck both retained truncated evidence calls with the same wire messages."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
import httpx
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.engine import validate_slice,units_from
from case_experience.models import SliceBatch
from case_experience.provider import Models
from case_experience.run_manifest import write_private


def read(path):
    return json.loads(path.read_text())


async def main():
    os.umask(0o077)
    os.chdir('/data/case-experience-engine')
    root=Path(__file__).resolve().parent
    parent=root.parent/'recent-comparable-slices-v1'
    failures=[read(p) for p in sorted(parent.glob('S*.result.json')) if read(p)['status']=='FAILED']
    assert len(failures)==2
    selected_samples=globals().get('SELECTED_SAMPLES')
    if selected_samples is not None:
        failures=[item for item in failures if item['sample'] in selected_samples]
        assert {item['sample'] for item in failures}==set(selected_samples)
    settings=Settings.load().model_copy(update={'runs_dir':root/'traces','max_output_tokens':10000,'evidence_output_tokens':10000,'concurrency':1})
    write_private(root/'protocol.json',{'stage':STAGE,'samples':[x['sample'] for x in failures],
        'selection':'all originally truncated slices' if selected_samples is None else list(selected_samples),
        'allow_prompt_update':globals().get('ALLOW_PROMPT_UPDATE',False),'output_limit':10000,'clinical_validation':False})
    results=[]
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=Models(settings,http)
        for failure in failures:
            original,=[p for p in (parent/'traces').iterdir() if p.name.startswith(failure['sample']+'_')]
            calls=[(p,read(p)) for p in original.glob('model_evidence_*.json') if 'messages' in read(p)]
            assert len(calls)==1
            source,saved=calls[0]
            assert saved['raw_response']['choices'][0]['finish_reason']=='length'
            source_sha=hashlib.sha256(source.read_bytes()).hexdigest()
            payload=json.loads(saved['messages'][1]['content'])
            trace=Trace(settings.runs_dir,'TOKEN_RECHECK_'+failure['sample'],settings)
            for name in ('00_question','01_case_plan','raw_timelines'):
                trace.save(name,read(original/(name+'.json')))
            result={'sample':failure['sample'],'status':'FAILED','source_call_sha256':source_sha}
            try:
                async with asyncio.timeout(240):
                    batch=await models.call('evidence',payload,SliceBatch,trace)
                actual,=[read(p) for p in trace.path.glob('model_evidence_*.json') if 'messages' in read(p)]
                assert actual['messages'][1:]==saved['messages'][1:]
                if not globals().get('ALLOW_PROMPT_UPDATE',False):
                    assert actual['messages']==saved['messages']
                cases={p['case_id']:p for p in payload['cases']}
                assert {c.case_id for c in batch.cases}==set(cases) and len(batch.cases)==len(cases)
                for item in batch.cases:validate_slice(item,cases[item.case_id],set(payload['plan']['case_goals']))
                trace.save('05_case_evidence',batch.cases)
                units=units_from(batch.cases,cases)
                trace.save('evidence_units',{'case_evidence_units':units})
                result.update(status='EXTRACTED',units=len(units),completion_tokens=actual['raw_response'].get('usage',{}).get('completion_tokens'),
                              user_input_exact=True,system_prompt_changed=actual['messages'][0]!=saved['messages'][0])
            except Exception as exc:
                result['error_type']=type(exc).__name__
            assert hashlib.sha256(source.read_bytes()).hexdigest()==source_sha
            trace.save('result',result)
            write_private(root/(failure['sample']+'.result.json'),result)
            results.append(result)
    write_private(root/'summary.json',{'status':'FINISHED','planned':len(failures),'results':results,'knowledge_calls':False,'clinical_validation':False})


if __name__=='__main__':
    asyncio.run(main())
