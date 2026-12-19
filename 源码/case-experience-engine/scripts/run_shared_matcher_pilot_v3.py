"""Frozen two-case 2x2 rerun through the separate shared matcher service."""
import argparse
import asyncio
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from time import monotonic

import httpx
import run_patient20_pilot as base
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.engine import current_input
from case_experience.models import BuildRequest, Guard

ROOT=base.ROOT
MATCHER=ROOT.parent/'clinical-trajectory-matcher'
OUT=base.DATA/'shared_matcher_pilot_v3_20261011'
PROTOCOL=ROOT/'docs/experiments/pilot_protocol_20261011_v3.md'


def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def code_hashes():
    result={}
    for root,folder in ((ROOT,'src/case_experience'),(MATCHER,'src/clinical_matcher')):
        for path in sorted((root/folder).rglob('*')):
            if path.suffix in {'.py','.txt'}:
                result[str(path)]=sha(path)
    result[str(Path(__file__))]=sha(Path(__file__))
    result[str(ROOT/'scripts/run_patient20_pilot.py')]=sha(ROOT/'scripts/run_patient20_pilot.py')
    return result


def local_index_hashes():
    return {p.name:sha(p) for p in (ROOT/'data').glob('*index.sqlite3')}


async def prepare():
    if (OUT/'manifest.json').exists():
        raise ValueError('RUN_ALREADY_FROZEN; use run to resume, never overwrite')
    old=base.read(base.OUT/'manifest.json')
    gold=base.read(base.OUT/'evaluator_only/gold.json')
    assert base.digest(gold)==base.read(base.OUT/'gold.freeze.json')['gold_hash']
    settings=Settings.load()
    assert settings.mode=='live'
    # Read-only configuration/coverage endpoints; never builds or copies an index.
    async with httpx.AsyncClient(timeout=60,trust_env=False) as client:
        r=await client.get('http://127.0.0.1:8776/case-experience/v1/status');r.raise_for_status()
        status=r.json()
        r=await client.get('http://127.0.0.1:8765/api/experience-status');r.raise_for_status()
        matcher_status=r.json()
    patients=[]
    for entry in old['patients']:
        case=base.read(base.DATA/'candidate_split/model_inputs'/f"{entry['study_id']}.json")
        assert base.digest(case)==entry['current_source_hash']
        req=BuildRequest.model_validate({**entry['request'],
            'request_id':'SHARED_PILOTV3_'+entry['study_id'],
            'excluded_patient_ids':old['excluded_patient_ids']})
        patients.append({**entry,'request':req.model_dump(mode='json')})
    manifest={**old,'protocol_hash':sha(PROTOCOL),'previous_manifest_hash':base.digest(old),
        'code_hashes':code_hashes(),'configuration':settings.public(),
        'production_prompt_hashes':{p.name:sha(p) for p in base.PROMPT_ROOT.glob('*.txt')},
        'patients':patients,'status_before':status,'matcher_status_before':matcher_status,
        'local_index_hashes_before':local_index_hashes(),
        'generation':{**old['generation'],'max_input_chars':settings.max_input_chars,
                      'max_bundle_chars':settings.max_bundle_chars,
                      'answer_timeout_ms':settings.answer_timeout_ms}}
    # Answer and evaluator behavior stay frozen independently from upstream fixes.
    for name in ('reasoner.txt','guard.txt'):
        assert manifest['production_prompt_hashes'][name]==old['production_prompt_hashes'][name]
    assert settings.reasoner_model==old['configuration']['reasoner_model']
    base.save(OUT/'manifest.json',manifest)
    base.save(OUT/'evaluator_only/gold.json',gold)
    base.save(OUT/'gold.freeze.json',{'gold_hash':base.digest(gold),'protocol_hash':manifest['protocol_hash'],
        'source_freeze_hash':sha(base.OUT/'gold.freeze.json'),
        'frozen_at':datetime.now().astimezone().isoformat()})
    print('PREPARED: frozen P01/P02, same prompts and labels; shared matcher only',flush=True)


async def run():
    manifest=base.read(OUT/'manifest.json')
    assert (OUT/'gold.freeze.json').exists()
    assert code_hashes()==manifest['code_hashes'], 'CODE_CHANGED_AFTER_FREEZE'
    settings=Settings.load()
    assert settings.public()==manifest['configuration'], 'CONFIG_CHANGED_AFTER_FREEZE'
    async with httpx.AsyncClient(timeout=max(660,settings.http_timeout_seconds),trust_env=False) as http:
        models=base.PilotModels(settings,http)
        for entry in manifest['patients']:
            sid=entry['study_id'];req=BuildRequest.model_validate(entry['request'])
            path=OUT/f'{sid}_experience.json'
            if not path.exists():
                print(f'BUILD_START {sid}',flush=True)
                started=monotonic()
                r=await http.post('http://127.0.0.1:8776/case-experience/v1/build',json=req.model_dump(mode='json'))
                r.raise_for_status();experience=r.json();base.save(path,experience)
                print(json.dumps({'study_id':sid,'phase':'build_done','status':experience['status'],
                    'reason':experience['reason'],'seconds':round(monotonic()-started,1),
                    'counts':{k:experience.get('diagnostics',{}).get(k) for k in ('recalled_count','above_min_score_count','comparable_count','with_followup_count','evidence_case_count')}},ensure_ascii=False),flush=True)
            experience=base.read(path)
            usable=experience['status']=='READY' and experience['case_useful']
            if usable:
                assert not set(experience['provenance']['case_ids'])&set(manifest['excluded_patient_ids'])
            for arm in entry['execution_order']:
                path=OUT/f'{sid}_{arm}.json'
                if path.exists():continue
                variant,enhanced=base.ARMS[arm]
                result={'study_id':sid,'arm':arm,'prompt_variant':variant,'corrected':False,
                    'current_input_hash':base.digest(current_input(req)),
                    'experience_hash':base.digest(experience['case_experience_bundle']) if enhanced and usable else None}
                if enhanced and not usable:
                    base.save(path,{**result,'status':'NO_FROZEN_EXPERIENCE','prediction':None});continue
                payload={**current_input(req),'FIXED_KNOWLEDGE':[],
                    'CURRENT_INPUT_PROVENANCE':'original_records_availability_proxy',
                    'FORECAST_TARGET_DATE':entry['target_date']}
                if enhanced:
                    payload['CASE_EXPERIENCE']=experience['case_experience_bundle']
                    payload['EXPERIENCE_PROVENANCE']='retrospective_summary_not_historical_availability'
                trace=Trace(OUT/'traces',f'{sid}_{arm}',settings);trace.save('final_input',payload)
                print(f'ANSWER_START {sid} {arm}',flush=True);started=monotonic()
                try:
                    async with asyncio.timeout(settings.answer_timeout_ms/1000):
                        forecast=await models.forecast(manifest['prompts'][variant],payload,trace)
                        trace.save('draft',forecast)
                        guard=await models.call('guard',{**payload,'DRAFT':forecast.model_dump_json()},Guard,trace)
                        trace.save('guard',guard)
                        if not guard.passed():
                            result['corrected']=True
                            forecast=await models.forecast(manifest['prompts'][variant],
                                {**payload,'DRAFT':forecast.model_dump(),'GUARD_ERRORS':guard.model_dump()},trace)
                            guard=await models.call('guard',{**payload,'DRAFT':forecast.model_dump_json()},Guard,trace)
                            trace.save('guard_after_correction',guard)
                        result.update(status='READY' if guard.passed() else 'UNVERIFIED',
                                      prediction=forecast.model_dump() if guard.passed() else None)
                except Exception as exc:
                    result.update(status='TIMEOUT' if isinstance(exc,TimeoutError) else 'FAILED',
                                  prediction=None,error_type=type(exc).__name__)
                result.update(elapsed_seconds=round(monotonic()-started,3),trace_path=str(trace.path))
                base.save(path,result);print(f"ANSWER_DONE {sid} {arm} {result['status']}",flush=True)
    base.save(OUT/'verification.json',{'local_indexes_unchanged':local_index_hashes()==manifest['local_index_hashes_before'],
                                     'code_unchanged':code_hashes()==manifest['code_hashes']})


def evaluate():
    base.OUT=OUT;base.evaluate()
    result=base.read(OUT/'evaluation.json')
    scores=result['all_selected_accuracy_failure_as_zero']
    packs=[base.read(OUT/f'{sid}_experience.json')['status']=='READY' for sid in ('P01','P02')]
    passed=all(packs) and result['fully_comparable_patients']==2 and scores['B']>=scores['A'] and scores['D']>=scores['C'] and (scores['B']>scores['A'] or scores['D']>scores['C'])
    result['expansion_gate_passed']=passed
    base.save(OUT/'evaluation.json',result)
    print(json.dumps({'expansion_gate_passed':passed,'output':str(OUT)},ensure_ascii=False),flush=True)


if __name__=='__main__':
    os.umask(0o077)
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['prepare','run','evaluate'])
    action=parser.parse_args().action
    if action=='evaluate':evaluate()
    else:asyncio.run({'prepare':prepare,'run':run}[action]())
