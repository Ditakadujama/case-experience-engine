"""Apply normal preparation to every frozen non-case task."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,STAGE+'/src')
from case_experience.app import create_app
from case_experience.config import Settings
from case_experience.models import BuildRequest
from case_experience.run_manifest import write_private


async def main():
    os.umask(0o077)
    os.chdir('/data/case-experience-engine')
    root=Path(__file__).resolve().parent
    corpus_directory=globals().get('CORPUS_DIRECTORY','logged-noncase-contexts-v2')
    source=root.parent/corpus_directory/'cases.private.json'
    source_sha=hashlib.sha256(source.read_bytes()).hexdigest()
    assert source_sha==json.loads((source.parent/'summary.json').read_text())['cases_sha256']
    entries=json.loads(source.read_text())
    expected=globals().get('EXPECTED_QUESTIONS',15)
    assert len(entries)==expected and all(item['status']=='PREPARED' for item in entries)
    settings=Settings.load().model_copy(update={'runs_dir':root/'traces','max_timeout_ms':300000,'concurrency':1})
    app=create_app(settings)
    write_private(root/'protocol.json',{'stage':STAGE,'source_sha256':source_sha,'questions':expected,
        'corpus_directory':corpus_directory,'selection':'all frozen corpus tasks, original questions and contexts',
        'scope':'normal prepare stage only','concurrency':1,'knowledge_calls':False,
        'planner_prompt_sha256':hashlib.sha256((Path(STAGE)/'src/case_experience/prompts/planner.txt').read_bytes()).hexdigest(),
        'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
    results=[]
    async with app.router.lifespan_context(app):
        for item in entries:
            request=BuildRequest.model_validate({**item['request'],'request_id':'TASK_PLAN_'+item['sample']})
            result={'sample':item['sample'],'kind':item['task_kind']}
            try:
                async with asyncio.timeout(180):
                    response=await app.state.engine.prepare(request)
                result.update(status=response.status,need_case=response.plan.need_case_experience if response.plan else None,
                              trace_id=response.trace_id)
            except Exception as exc:
                result.update(status='ERROR',error_type=type(exc).__name__)
            write_private(root/(item['sample']+'.json'),result)
            results.append(result)
            report={'status':'RUNNING','planned':expected,'completed':len(results),
                    'statuses':dict(Counter(row['status'] for row in results)),
                    'need_case_count':sum(row.get('need_case') is True for row in results),
                    'answers_generated':0,'clinical_validation':False}
            write_private(root/'summary.json',report)
    assert hashlib.sha256(source.read_bytes()).hexdigest()==source_sha
    report['status']='FINISHED'
    write_private(root/'summary.json',report)


if __name__=='__main__':
    try:
        asyncio.run(main())
    except Exception as exc:
        write_private(Path(__file__).resolve().parent/'runner_failure.json',{'type':type(exc).__name__})
        raise SystemExit(1)
