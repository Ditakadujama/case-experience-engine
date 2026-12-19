"""Select a real supported problem cohort before replay; never use future outcomes for selection."""
import asyncio
from collections import defaultdict
import importlib.util
import json
import os
from pathlib import Path
import sys
from urllib.request import build_opener,ProxyHandler
from urllib.parse import quote,urlencode

import httpx

directory=Path(__file__).parent
sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from clinical_matcher.config import Settings as MatcherSettings
from clinical_matcher.engine import Engine as MatcherEngine
from clinical_matcher.store import Store
from clinical_matcher.trajectory import relation

s=MatcherSettings.load(Path('/data/clinical-trajectory-matcher'))
cases=MatcherEngine(s,Store(s)).load_recall_cases()
groups=defaultdict(list)
for cid,case in cases.items():
    if case['input_kind']!='summary_day':
        continue
    for fact in case['facts']:
        if fact.kind not in ('diagnosis','symptom','organ_state') or fact.role!='current' or fact.polarity!='present' or fact.state=='unknown':
            continue
        if relation(fact,fact)['status']!='matched':
            continue
        key=(fact.concept,fact.kind,fact.site,fact.laterality,fact.state,fact.severity,fact.unit)
        groups[key].append((cid,case['patient_id'],fact))
ranked=sorted(groups.items(),key=lambda pair:(-len({pid for _,pid,_ in pair[1]}),str(pair[0])))
opener=build_opener(ProxyHandler({}))
selected=None;contexts_checked=0
for key,group in ranked:
    patients={pid for _,pid,_ in group}
    if len(patients)<4:
        break
    def complexity(item):
        case=cases[item[0]]
        day=item[2].archive_date
        problems={f.concept for f in case['facts'] if f.archive_date<=day
                  and f.role=='current' and f.kind in ('diagnosis','symptom','organ_state')
                  and f.polarity!='absent'}
        return (len(problems),day,item[1])
    for cid,pid,fact in sorted(group,key=complexity):
        anchor=fact.archive_date.isoformat()+'T00:00:00+08:00'
        url='http://127.0.0.1:8776/case-experience/v1/context/'+quote(pid,safe='')+'?'+urlencode({'anchor_time':anchor})
        contexts_checked+=1
        try:
            with opener.open(url,timeout=15) as response:request=json.load(response)
        except Exception:
            continue
        current=request['current_patient_key_context']
        visible='\n'.join([current.get('patient_summary',''),current.get('recent_course',''),*current.get('current_treatments',[])])
        if fact.evidence.quote not in visible:
            continue
        selected=(request,key,len(patients),cid)
        break
    if selected or contexts_checked>=20:
        break
if not selected:
    print(json.dumps({'status':'NO_SUPPORTED_VISIBLE_SAMPLE','contexts_checked':contexts_checked}),flush=True)
    raise SystemExit(0)

request,key,cohort,cid=selected
request.update(request_id='SUPPORTED_SIMPLE_20261111',timeout_ms=300000,use_case=True,
    doctor_question=f'围绕当前明确记录的“{key[0]}”，参考相似历史病例的后续病程分支，说明可参考的变化及重要差异。不要将历史结局视为当前患者已发生。')
private=directory/'selection.private.json'
private.write_text(json.dumps({'request':request,'selection_signature':key,
    'indexed_patients_with_signature':cohort,'query_case':cid},ensure_ascii=False,indent=2));private.chmod(0o600)
print(json.dumps({'stage':'SELECTED','indexed_patients_with_same_signature':cohort,
    'contexts_checked':contexts_checked,'selection_uses_future_outcomes':False}),flush=True)

sys.path.insert(0,STAGE+'/src')
spec=importlib.util.spec_from_file_location('case_experience.summary_source',SUMMARY_SOURCE)
module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
from case_experience.app import create_app
from case_experience.config import Settings
os.chdir('/data/case-experience-engine')
settings=Settings.load().model_copy(update={'max_timeout_ms':300000,'runs_dir':directory/'traces'})

async def main():
    import shutil
    import case_experience.provider as provider
    prompts=directory/'prompts'
    shutil.copytree(provider.PROMPT_ROOT,prompts)
    (prompts/'planner.txt').write_text(PLANNER)
    provider.PROMPT_ROOT=prompts
    app=create_app(settings)
    async with app.router.lifespan_context(app),httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1',trust_env=False) as client:
        response=await client.post('/case-experience/v1/answer',json=request)
        response.raise_for_status()
        result=response.json()
        experience=result.get('experience',{})
        return {'status':result.get('status'),'experience_status':experience.get('status'),
            'experience_used':experience.get('case_useful'),'has_answer':bool(result.get('answer')),
            'trace_id':result.get('trace_id'),
            'counts':{key:value for key,value in experience.get('diagnostics',{}).items() if isinstance(value,(int,float))},
            'scope':'supported-problem engineering replay, not clinical performance sample'}
print(json.dumps(asyncio.run(main())),flush=True)
