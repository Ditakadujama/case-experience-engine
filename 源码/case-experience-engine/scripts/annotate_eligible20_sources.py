"""Independent source-only factual labels; never reads or produces forecasts."""
import asyncio
import os
from datetime import datetime
import httpx
import run_patient20_pilot as base
import run_eligible20_experiment as experiment

async def main():
    os.umask(0o077)
    out=experiment.OUT
    path=out/'evaluator_only/annotation_preflight.freeze.json'
    plan=base.read(out/'selection_plan.private.json')
    settings=experiment.Settings.load()
    freeze={'protocol_hash':experiment.sha(experiment.PROTOCOL),'code_hashes':experiment.code_hashes(),
        'inventory_hash':base.digest(plan),'label_system_hash':base.digest(experiment.LABEL_SYSTEM),
        'verifier_hash':base.digest(experiment.VERIFY_SYSTEM),'configuration':settings.public(),
        'max_output_tokens':3000,'temperature':0,'candidate_limit':120,
        'scope':'source_only_factual_labels_no_predictions_no_case_experience',
        'created_at':datetime.now().astimezone().isoformat()}
    if path.exists():
        old=base.read(path)
        for key in ('protocol_hash','code_hashes','inventory_hash','label_system_hash','verifier_hash','configuration'):
            if freeze[key]!=old[key]:raise ValueError('SOURCE_ANNOTATION_FREEZE_CHANGED')
    else:base.save(path,freeze)
    execution=out/'evaluator_only/annotation_execution.json'
    base.save(execution,{'pid':os.getpid(),'status':'running','last_study_id':None})
    processed=[]
    async with httpx.AsyncClient(timeout=settings.http_timeout_seconds,trust_env=False) as http:
        models=experiment.SourceModels(settings,http)
        for entry in plan['candidates'][:120]:
            if entry['prepared_status']!='READY_FOR_SOURCE_REVIEW':continue
            label=await experiment.annotate(entry,models,settings)
            processed.append({'study_id':entry['study_id'],'status':label['status'],'eligible':label.get('eligible')})
            base.save(execution,{'pid':os.getpid(),'status':'running','last_study_id':entry['study_id'],
                'completed':len(processed),'scorable':sum(bool(r['eligible']) for r in processed)})
    if experiment.code_hashes()!=freeze['code_hashes']:raise ValueError('CODE_CHANGED_DURING_SOURCE_ANNOTATION')
    base.save(out/'evaluator_only/annotation_initial_completed.json',{'processed':processed,
        'freeze_hash':base.digest(base.read(path)),'completed_at':datetime.now().astimezone().isoformat()})
    base.save(execution,{'pid':os.getpid(),'status':'completed','completed':len(processed),
        'scorable':sum(bool(r['eligible']) for r in processed)})
    print('SOURCE_ONLY_INITIAL_LABELS_COMPLETED',len(processed),flush=True)

if __name__=='__main__':asyncio.run(main())
