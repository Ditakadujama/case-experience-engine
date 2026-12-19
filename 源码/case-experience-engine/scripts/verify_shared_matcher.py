"""Two-case integration check; reuses frozen known inputs, never hidden outcomes."""
import asyncio
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
import httpx

ROOT=Path(__file__).resolve().parents[1]


def save(path,value):
    descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(descriptor,'w') as output:json.dump(value,output,ensure_ascii=False,indent=2)
    path.chmod(0o600)


def index_hashes():
    return {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT/'data').glob('*index.sqlite3')}


async def main():
    source=ROOT/'data/experiments/patient20_20261009/pilot_v1/manifest.json'
    frozen=json.loads(source.read_text())
    stamp=datetime.now().strftime('%Y%m%d_%H%M%S')
    output=source.parent.parent/('shared_matcher_validation_'+stamp)
    output.mkdir(mode=0o700)
    before=index_hashes();results=[]
    async with httpx.AsyncClient(base_url='http://127.0.0.1:8776',timeout=660,trust_env=False) as client:
        status=await client.get('/case-experience/v1/status');status.raise_for_status()
        save(output/'status_before.json',status.json())
        for entry in frozen['patients'][:2]:
            req={**entry['request'],'request_id':'SHARED_'+stamp+'_'+entry['study_id'],
                 'excluded_patient_ids':frozen['excluded_patient_ids']}
            save(output/(entry['study_id']+'_request.json'),req)
            print(json.dumps({'study_id':entry['study_id'],'phase':'started'}),flush=True)
            response=await client.post('/case-experience/v1/build',json=req)
            response.raise_for_status();result=response.json()
            save(output/(entry['study_id']+'_response.json'),result)
            summary={'study_id':entry['study_id'],'status':result['status'],'reason':result['reason'],
                     'trace_id':result['trace_id'],'diagnostics':result.get('diagnostics',{}),
                     'timings_ms':result.get('timings_ms',{})}
            results.append(summary)
            print(json.dumps({k:summary[k] for k in ('study_id','status','reason','trace_id')},ensure_ascii=False),flush=True)
        status=await client.get('/case-experience/v1/status');status.raise_for_status()
        save(output/'status_after.json',status.json())
    save(output/'verification.json',{'input_manifest_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
        'local_index_hashes_before':before,'local_index_hashes_after':index_hashes(),
        'local_indexes_unchanged':before==index_hashes(),'results':results})
    print(json.dumps({'output':str(output),'local_indexes_unchanged':before==index_hashes()}),flush=True)


if __name__=='__main__':asyncio.run(main())
