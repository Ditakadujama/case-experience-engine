"""Exercise real context, broad recall, and source verification without model calls."""
import asyncio
import json
import os
from pathlib import Path
import sys
from urllib.parse import quote

sys.path.insert(0,STAGE+'/src')
import httpx
from case_experience.config import Settings
from case_experience.models import BuildRequest
from case_experience.matcher_retriever import MatcherRetriever,query_documents
from case_experience.summary_source import SummarySource
from case_experience.adapters import MatcherClient

os.umask(0o077)
os.chdir('/data/case-experience-engine')
settings=Settings.load()
frozen=Path('/data/.ce-remediation-20261111/frozen-recall-ablation-v2')
cohort=json.loads((frozen/'cohort.private.json').read_text())
keys={q['query_case'] for q in cohort['queries']}
patients={}
for line in (frozen/'case_fact_snapshots.private.jsonl').open():
    row=json.loads(line)
    if row['case_id'] in keys:patients[row['case_id']]=row['patient_id']
directory=Path('/data/.ce-remediation-20261111/live-context-provenance-roundtrip')
directory.mkdir(mode=0o700)
class Trace:
    def __init__(self):self.diagnostics={}
    def save(self,name,value):
        (directory/(name+'.private.json')).write_text(json.dumps(value,ensure_ascii=False))

async def main():
    async with httpx.AsyncClient(trust_env=False,timeout=120) as http:
        for query in cohort['queries']:
            response=await http.get('http://127.0.0.1:8776/case-experience/v1/context/'+quote(patients[query['query_case']],safe=''),
                params={'anchor_time':query['anchor_date']+'T00:00:00+08:00'})
            response.raise_for_status()
            request=BuildRequest.model_validate(response.json())
            docs=query_documents(request)
            if any(d['document_time']<request.query_anchor_time.isoformat() for d in docs):break
        request.experience_recall_mode='broad'
        (directory/'request.private.json').write_text(request.model_dump_json())
        assert all(d['available_at'] is None and d['snapshot_at'] is not None for d in docs)
        trace=Trace()
        retriever=MatcherRetriever(settings,MatcherClient(settings,http),SummarySource(settings))
        async with asyncio.timeout(150):cases=await retriever.search(request,None,trace)
        assert all(case.patient_id!=request.query_patient_id for case in cases)
        result={'status':'FINISHED','query_sample':query['sample'],'query_documents':len(docs),
            'earlier_dated_documents':sum(d['document_time']<request.query_anchor_time.isoformat() for d in docs),
            'unknown_availability_documents':sum(d['available_at'] is None for d in docs),
            'returned_cases':len(cases),'source_rejections':trace.diagnostics.get('matcher_local_source_rejected_count'),
            'self_patient_excluded':True,'model_calls':0,'source_scope':'real APIs and source snapshots',
            'clinical_comparability':'UNCONFIRMED: broad retrieval is a protocol test only'}
        (directory/'result.json').write_text(json.dumps(result,indent=2))
        print(json.dumps(result))

asyncio.run(main())
