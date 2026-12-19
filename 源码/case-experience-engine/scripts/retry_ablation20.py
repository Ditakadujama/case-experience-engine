"""Replace failed experimental outputs with the first valid same-input rerun."""
import asyncio
import json
import os
import sys
from pathlib import Path
from time import monotonic

import httpx
from case_experience.config import Settings
from run_ablation20 import PRIVATE, read, save, digest, export

RETRY = PRIVATE / 'replacement_attempts'
VALID_EXPERIENCE = {'READY', 'NO_USABLE_CASE', 'NOT_NEEDED'}


def acceptable(result, group):
    return (result.get('status') == 'READY' and bool(result.get('answer'))
            and (group == 'direct' or result.get('experience', {}).get('status') in VALID_EXPERIENCE))


async def main():
    os.umask(0o077)
    s = Settings.load()
    manifest = read(PRIVATE / 'manifest.json')
    assert s.public() == manifest['configuration'], 'Experimental configuration changed'
    RETRY.mkdir(exist_ok=True, mode=0o700)
    jobs = []
    for p in manifest['patients']:
        for group in ('direct', 'enhanced'):
            original = read(PRIVATE / 'before_replacements' / f"{p['study_id']}_{group}.json")
            if not acceptable(original['result'], group):
                jobs.append((p, group))
    # Failed final answers first, followed by failures in experience construction.
    jobs.sort(key=lambda j: (read(PRIVATE/'before_replacements'/f"{j[0]['study_id']}_{j[1]}.json")['result']['status'] == 'READY', j[0]['study_id'], j[1]))
    print(f'TARGETS {len(jobs)}', flush=True)
    limit = asyncio.Semaphore(2)
    async with httpx.AsyncClient(base_url='http://127.0.0.1:8776',
                                timeout=httpx.Timeout(900, connect=15), trust_env=False) as c:
        async def job(entry, group):
            sid = entry['study_id']
            target = PRIVATE/f'{sid}_{group}.json'
            async with limit:
                current = read(target)
                if acceptable(current['result'], group):
                    return
                for attempt in range(1, 7):
                    checkpoint = RETRY/f'{sid}_{group}_attempt{attempt}.json'
                    if checkpoint.exists():
                        row = read(checkpoint)
                    else:
                        payload = {**entry['input'], 'request_id':f'ABL20_FIX_{sid}_{group}_{attempt}', 'use_case':group=='enhanced'}
                        assert digest({k:v for k,v in payload.items() if k not in ('request_id','use_case')}) == entry['input_hash']
                        print(f'START {sid} {group} attempt={attempt}', flush=True)
                        started = monotonic()
                        try:
                            response = await c.post('/case-experience/v1/answer', json=payload)
                            response.raise_for_status()
                            result = response.json()
                        except Exception as exc:
                            result = {'status':'REQUEST_FAILED','answer':None,'experience':{},'error_type':type(exc).__name__}
                        row = {'study_id':sid,'group':group,'input_hash':entry['input_hash'],
                               'elapsed_seconds':round(monotonic()-started,3),'result':result,'replacement_attempt':attempt}
                        save(checkpoint,row)
                        print(f'DONE {sid} {group} attempt={attempt} answer={result.get("status")} experience={result.get("experience",{}).get("status")}',flush=True)
                    if acceptable(row['result'], group):
                        save(target,row)
                        export(manifest)
                        print(f'REPLACED {sid} {group} attempt={attempt}',flush=True)
                        return
                print(f'UNRESOLVED {sid} {group}',flush=True)
        await asyncio.gather(*(job(p,g) for p,g in jobs))
    unresolved = [{'study_id':p['study_id'],'group':g} for p,g in jobs if not acceptable(read(PRIVATE/f"{p['study_id']}_{g}.json")['result'],g)]
    summary = {'targeted':len(jobs),'replaced':len(jobs)-len(unresolved),'unresolved':unresolved}
    save(RETRY/'summary.json',summary)
    export(manifest)
    print(json.dumps(summary),flush=True)


if __name__ == '__main__':
    asyncio.run(main())
