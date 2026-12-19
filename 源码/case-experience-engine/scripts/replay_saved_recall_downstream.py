"""Exercise normal downstream build/answer with a recorded plan and recall reply."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
from time import monotonic
from uuid import uuid4

sys.path.insert(0,STAGE+'/src')
from case_experience.app import create_app
from case_experience.config import Settings
from case_experience.models import AnswerRequest,Plan
from case_experience.run_manifest import export_run_manifest,write_private


def read(path):
    return json.loads(path.read_text())


async def main():
    os.umask(0o077)
    os.chdir('/data/case-experience-engine')
    root=Path(__file__).resolve().parent
    original_root=root.parent/'recent-context-normal-answers-v2'
    original_answer=read(original_root/'LQ012_AUTO/answer.private.json')
    assert original_answer['experience']['status']=='TIMEOUT'
    previous=original_root/'traces'/original_answer['trace_id']
    files=[previous/(key+'.json') for key in ('00_original_question','01_case_plan','matcher_recall_request','matcher_recall','response')]
    original,plan_data,recall_request,recall_response,build_result=map(read,files)
    hashes={str(path):hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    assert build_result['timings_ms']['applicability']>0
    assert recall_response['retrieval_audit']['status']=='COMPLETED'
    plan=Plan.model_validate(plan_data)
    assert plan.need_case_experience
    token=uuid4().hex
    request=AnswerRequest.model_validate({**original,'request_id':'SAVED_RECALL_DOWNSTREAM_LQ012','plan_token':token})
    assert request.use_case and not request.retrieve_fixed_knowledge and request.fixed_knowledge==[]
    settings=Settings.load().model_copy(update={'runs_dir':root/'traces','max_timeout_ms':300000,'concurrency':1})
    app=create_app(settings)
    engine=app.state.engine
    requests=0

    class SavedMatcher:
        async def recall(self,payload):
            nonlocal requests
            assert payload==recall_request
            requests+=1
            return recall_response

    class NoKnowledge:
        async def retrieve(self,*args,**kwargs):
            raise AssertionError('KNOWLEDGE_CALL_FORBIDDEN')

    write_private(root/'protocol.json',{'sample':'LQ012','source_sha256':hashes,'candidate_stage':STAGE,
        'scope':'normal downstream build and answer, recorded exact plan and matcher response; planner and recall latency excluded',
        'candidate_source_revalidated_by_normal_retriever':True,'budget_ms':request.timeout_ms,'model_concurrency':1,
        'rerank_min_score':settings.rerank_min_score,'knowledge_calls':False,'clinical_validation':False,
        'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
    async with app.router.lifespan_context(app):
        engine.retriever.matcher=SavedMatcher()
        engine.fixed_retriever=NoKnowledge()
        trace=engine.trace(request)
        trace.save('01_case_plan',plan)
        engine.prepared[token]={'plan':plan,'trace':trace,'identity':engine.plan_identity(request),
                               'expires':monotonic()+300,'request_id':request.request_id}
        async with asyncio.timeout(540):
            result=await engine.answer(request)
    assert requests==1 and result['trace_id']==trace.trace_id
    assert hashes=={str(path):hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    assert read(trace.path/'09_fixed_knowledge.json')==[]
    write_private(root/'answer.private.json',result)
    export_run_manifest(trace.path,settings,source_root=Path(STAGE))
    experience=result['experience']
    diagnostics=experience.get('diagnostics',{})
    summary={'status':'FINISHED','answer_status':result['status'],'build_status':experience['status'],
             'case_supplied':'CASE_EXPERIENCE' in read(trace.path/'10_final_input.json'),
             'recalled':diagnostics.get('recalled_count'),'above_score_floor':diagnostics.get('above_min_score_count'),
             'comparable':diagnostics.get('comparable_count'),'timings_ms':experience.get('timings_ms',{}),
             'recorded_matcher_requests_matched':requests,'original_files_unchanged':True,'clinical_validation':False}
    write_private(root/'summary.json',summary)
    print(json.dumps(summary),flush=True)


if __name__=='__main__':
    try:
        asyncio.run(main())
    except Exception as exc:
        import traceback
        write_private(Path(__file__).resolve().parent/'runner_failure.json',
                      {'type':type(exc).__name__,'frames':[{'file':Path(f.filename).name,'line':f.lineno,'function':f.name}
                       for f in traceback.extract_tb(exc.__traceback__)]})
        raise SystemExit(1)
