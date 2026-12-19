"""Run normal answers for fixed recent-context cases and non-case controls."""
import asyncio
from collections import Counter
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
sys.path.insert(0,MATCHER_STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
import httpx
from case_experience.adapters import MatcherClient
from case_experience.app import create_app
from case_experience.config import Settings
from case_experience.models import AnswerRequest,Plan
from case_experience.run_manifest import export_run_manifest,write_private
from clinical_matcher.app import create_app as create_matcher
from clinical_matcher.config import Settings as MatcherSettings


def read(path):
    return json.loads(path.read_text())


async def main():
    os.umask(0o077)
    os.chdir('/data/case-experience-engine')
    root=Path(__file__).resolve().parent
    corpus_directory=globals().get('CORPUS_DIRECTORY')
    if corpus_directory:
        corpus=root.parent/corpus_directory/'cases.private.json'
        assert hashlib.sha256(corpus.read_bytes()).hexdigest()==read(corpus.parent/'summary.json')['cases_sha256']
        entries=read(corpus)
        assert len(entries)==globals().get('EXPECTED_QUESTIONS',116)
        assert all(entry['status']=='PREPARED' for entry in entries)
        selected_samples=globals().get('SELECTED_SAMPLES')
        if selected_samples is not None:
            by_sample={entry['sample']:entry for entry in entries}
            assert len(selected_samples)==len(set(selected_samples))
            entries=[by_sample[sample] for sample in selected_samples]
        requests=[(entry['sample'],entry.get('task_kind','PATIENT_CLINICAL'),corpus,entry['request'],True)
                  for entry in entries]
        selected=[entry['sample'] for entry in entries]
        controls=[]
    else:
        pairs=root.parent/'recent-context-extraction-pairs-v2'
        noncase=root.parent/'logged-noncase-contexts-v2'
        selected=read(pairs/'protocol.json')['selected_samples'][:3]
        assert len(selected)==3 and read(pairs/'summary.json')['status']=='FINISHED'
        corpus=noncase/'cases.private.json'
        assert hashlib.sha256(corpus.read_bytes()).hexdigest()==read(noncase/'summary.json')['cases_sha256']
        controls=read(corpus)
        assert len(controls)==15 and all(e['status']=='PREPARED' for e in controls)
        requests=[(sample,'RECENT_CONTEXT',pairs/sample/'new/00_request.json',
                   read(pairs/sample/'new/00_request.json'),True) for sample in selected]
        requests.extend((entry['sample'],entry['task_kind'],corpus,entry['request'],use_case)
                        for entry in controls for use_case in (True,False))
    paths={path for _,_,path,_,_ in requests}
    saved_plans=globals().get('SAVED_PLANS',{})
    assert set(saved_plans)<=set(selected)
    paths.update(Path(path) for path in saved_plans.values())
    hashes={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    overrides=globals().get('SETTINGS_OVERRIDES',{})
    baseline={} if globals().get('PRESERVE_RUNTIME_BUDGETS') else {'max_timeout_ms':300000,'concurrency':1}
    settings=Settings.load().model_copy(update={**baseline,**overrides,'runs_dir':root/'traces'})
    budget_fields=('timeout_ms','max_timeout_ms','recall_timeout_ms','answer_timeout_ms','http_timeout_seconds',
                   'concurrency','max_input_chars','max_output_tokens','evidence_output_tokens',
                   'evidence_grace_seconds')
    write_private(root/'protocol.json',{'experience_stage':STAGE,'matcher_stage':MATCHER_STAGE,
        'snapshot':str(root/'index'),'input_sha256':hashes,'recent_samples':selected,
        'recent_selection':(
            'explicitly selected frozen corpus entries' if globals().get('SELECTED_SAMPLES') is not None
            else 'all frozen corpus entries' if corpus_directory
            else 'first 3 fixed extraction pairs, independent of outcomes'),
        'noncase_questions':len(controls),'noncase_conditions':['automatic case decision','case disabled'],
        'knowledge_calls':False,'clinical_validation':False,'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'settings_overrides':overrides,'corpus_directory':corpus_directory,
        'effective_budgets':{field:getattr(settings,field) for field in budget_fields},
        'request_timeout_override_ms':globals().get('REQUEST_TIMEOUT_MS'),
        'saved_plans':saved_plans})
    app=create_app(settings)
    engine=app.state.engine
    if saved_plans:
        original_plan=engine.plan
        plans={f'RECENT_{sample}_AUTO':(Plan.model_validate(read(Path(path))),hashes[str(Path(path))])
               for sample,path in saved_plans.items()}

        async def plan(request, trace):
            if request.request_id in plans:
                saved_plan,source_hash=plans[request.request_id]
                trace.save('replay_saved_plan',{'source_sha256':source_hash})
                return saved_plan.model_copy(deep=True)
            return await original_plan(request,trace)

        engine.plan=plan
    class NoKnowledge:
        async def retrieve(self,*args,**kwargs):
            raise AssertionError('KNOWLEDGE_CALL_FORBIDDEN')
    engine.fixed_retriever=NoKnowledge()
    ms=replace(MatcherSettings.load(Path('/data/clinical-trajectory-matcher')),
               qdrant_path=root/'index',qdrant_url='',concurrency=settings.concurrency,
               provider_audit_dir=root/'model_calls',provider_audit_run_id=root.name)
    matcher=create_matcher(ms)
    results=[]
    async with app.router.lifespan_context(app),httpx.AsyncClient(
            transport=httpx.ASGITransport(app=matcher),base_url='http://127.0.0.1',
            trust_env=False,timeout=settings.http_timeout_seconds) as http:
        engine.retriever.matcher=MatcherClient(settings,http)
        for sample,kind,_,original,use_case in requests:
            label=sample+('_AUTO' if use_case else '_OFF')
            request=AnswerRequest.model_validate({**original,'request_id':'RECENT_'+label,
                                                  'plan_token':None,'use_case':use_case,
                                                  'timeout_ms':globals().get('REQUEST_TIMEOUT_MS',original['timeout_ms'])})
            assert not request.retrieve_fixed_knowledge and request.fixed_knowledge==[]
            directory=root/label
            directory.mkdir(mode=0o700,exist_ok=False)
            write_private(directory/'request.json',request.model_dump(mode='json'))
            result={'sample':sample,'kind':kind,'use_case':use_case}
            try:
                async with asyncio.timeout((settings.max_timeout_ms+settings.recall_timeout_ms+settings.answer_timeout_ms)/1000+50):
                    output=await engine.answer(request)
                write_private(directory/'answer.private.json',output)
                experience=output['experience']
                trace=root/'traces'/output['trace_id']
                assert read(trace/'09_fixed_knowledge.json')==[]
                result.update(answer_status=output['status'],build_status=experience['status'],
                              experience_supplied='CASE_EXPERIENCE' in read(trace/'10_final_input.json'),
                              enhanced=output['case_experience_used'])
                export_run_manifest(trace,settings,source_root=Path(STAGE))
            except Exception as exc:
                result.update(error_type=type(exc).__name__)
            write_private(directory/'result.json',result)
            results.append(result)
            write_private(root/'summary.json',summary(results,len(requests),'RUNNING'))
    assert hashes=={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    write_private(root/'summary.json',summary(results,len(requests),'FINISHED'))


def summary(results,total,status):
    return {'status':status,'planned':total,'completed':len(results),
            'answer_statuses':dict(Counter(r.get('answer_status','ERROR') for r in results)),
            'build_statuses':dict(Counter(r.get('build_status','ERROR') for r in results)),
            'enhanced':sum(r.get('enhanced',False) for r in results),
            'knowledge_calls':False,'clinical_validation':False}


if __name__=='__main__':
    try:
        asyncio.run(main())
    except Exception as exc:
        import traceback
        write_private(Path(__file__).resolve().parent/'runner_failure.json',
                      {'type':type(exc).__name__,'frames':[
                          {'file':Path(f.filename).name,'line':f.lineno,'function':f.name}
                          for f in traceback.extract_tb(exc.__traceback__)]})
        raise SystemExit(1)
