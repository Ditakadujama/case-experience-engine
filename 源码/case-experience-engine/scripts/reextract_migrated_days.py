"""Target previously extracted dates invalidated by the verified live migration."""
import asyncio
import fcntl
import os
from time import monotonic
from collections import Counter
import json
from pathlib import Path
import sys
from urllib.request import Request, ProxyHandler, build_opener

live = Path('/data/clinical-trajectory-matcher')
root = Path('/data/.ce-remediation-20261110')
sys.path.insert(0,str(live/'src'))
sys.path.append(str(live/'.venv/lib/python3.12/site-packages'))
from clinical_matcher.config import Settings
from clinical_matcher.models import ArchiveRow
from clinical_matcher.store import Store
from clinical_matcher.extract import Extractor
from clinical_matcher.providers import Providers

settings=Settings.load(live)
lock_fd=os.open(root/'projection-reextraction.lock',os.O_CREAT|os.O_WRONLY,0o600)
fcntl.flock(lock_fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
store=Store(settings)
configuration=settings.fingerprint()
active=settings.active_sources()
exclude={'content_hash':True,'metadata':{'parser_version'}}
previous={}
for name in JOURNALS:
    for line in (root/name).read_text().splitlines():
        for key,old,new in json.loads(line)['before_after']:
            previous[key]=(old,new)

pending=[]
with store.connection() as connection:
    busy=connection.execute("SELECT COUNT(*) n FROM jobs WHERE status IN ('queued','running')").fetchone()['n']
    if busy:
        raise ValueError('active_matcher_jobs')
    # Bound reads to the retained migration versions, then prioritize changes
    # that affect the underlying text or source offsets.
    items=list(previous.items())
    for offset in range(0,len(items),500):
        batch=items[offset:offset+500]
        placeholders=','.join(['(%s,%s)']*len(batch))
        params=[configuration,configuration]
        params.extend(value for key,(old,_) in batch for value in (key,old))
        matches=connection.execute("""SELECT r.record_key,r.payload,v.payload AS old_payload
            FROM extracts prior JOIN records r ON r.record_key=prior.record_key
            JOIN record_versions v ON v.record_key=prior.record_key AND v.content_hash=prior.content_hash
            LEFT JOIN extracts current ON current.record_key=r.record_key
                AND current.content_hash=r.content_hash AND current.configuration=%s
            WHERE prior.configuration=%s AND current.record_key IS NULL
                AND JSON_UNQUOTE(JSON_EXTRACT(prior.payload,'$.status')) IN ('ready','partial')
                AND (prior.record_key,prior.content_hash) IN ("""+placeholders+')', params).fetchall()
        for match in matches:
            row=ArchiveRow.model_validate_json(match['payload'])
            if row.source not in active or row.content_hash!=previous[row.record_key][1]:
                continue
            old=ArchiveRow.model_validate_json(match['old_payload'])
            changed=old.model_dump(exclude=exclude)!=row.model_dump(exclude=exclude)
            pending.append((changed,row))
pending.sort(key=lambda item:(not item[0], item[1].archive_date, item[1].record_key))


async def run():
    extractor=Extractor(settings,Providers(settings,store),store)
    counts=Counter()
    cases=set()
    deadline=monotonic()+MAX_RUNTIME_SECONDS
    for changed,row in pending[:LIMIT]:
        while True:
            if monotonic()>=deadline:
                counts['deadline_reached']+=1
                return counts,cases
            with store.connection() as connection:
                busy=connection.execute("SELECT COUNT(*) n FROM jobs WHERE status IN ('queued','running')").fetchone()['n']
            if not busy:
                break
            await asyncio.sleep(5)
        try:
            async with asyncio.timeout(min(120, max(1, deadline-monotonic()))):
                result=await extractor.extract(row)
        except TimeoutError:
            counts['timeout']+=1
            print(json.dumps({'status':'RUNNING','pending_before':len(pending),'counts':dict(counts)}),flush=True)
            continue
        saved=store.get_extract(row,configuration)
        if saved is None or saved.status!=result.status:
            raise ValueError('extraction_readback_failed')
        counts[result.status]+=1
        counts['changed_input_days']+=changed
        counts['facts']+=len(saved.facts)
        if saved.facts and saved.status in ('ready','partial'):
            cases.add(row.case_key)
        print(json.dumps({'status':'RUNNING','pending_before':len(pending),'counts':dict(counts)}),flush=True)
    return counts,cases

counts,cases=asyncio.run(run())
output={'status':'OK','pending_before':len(pending),
        'changed_input_pending_before':sum(changed for changed,_ in pending),
        'counts':dict(counts),'cases_with_usable_facts':len(cases)}
if cases and SUBMIT_VECTORS:
    opener=build_opener(ProxyHandler({}))
    body=json.dumps({'case_ids':sorted(cases),'vectors_only':True}).encode()
    req=Request('http://127.0.0.1:8765/api/build',body,{'Content-Type':'application/json'})
    with opener.open(req,timeout=10) as response:
        output['vector_job_id']=json.load(response)['job_id']
print(json.dumps(output,indent=2))
