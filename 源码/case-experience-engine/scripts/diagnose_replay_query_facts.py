"""Re-extract failed real replay queries and measure source coverage, server-side."""
import asyncio
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

live=Path('/data/case-experience-engine')
sys.path.insert(0,'/data/.ce-remediation-20261110/candidate-834d20ff478b/src')
sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from case_experience.models import BuildRequest
from case_experience.matcher_retriever import query_documents
from clinical_matcher.config import Settings
from clinical_matcher.models import ArchiveRow,digest
from clinical_matcher.store import Store
from clinical_matcher.providers import Providers
from clinical_matcher.extract import Extractor
from clinical_matcher.experience_recall import TransientExtracts,task_focus

s=Settings.load(Path('/data/clinical-trajectory-matcher'))
store=Store(s)
runs=live/(dotenv_values(live/'.env').get('CE_RUNS_DIR') or 'runs')
log=Path('/data/.ce-remediation-20261111/indexed-case-replay/run.private.log')

async def main():
    provider=Providers(s,store)
    extractor=Extractor(s,provider,TransientExtracts())
    outputs=[]
    for line in log.read_text().splitlines():
        try:result=json.loads(line)
        except ValueError:continue
        if result.get('sample') not in (1,3) or not result.get('trace_id'):continue
        reqdata=json.loads((runs/result['trace_id']/'00_question.json').read_text())
        reqdata.pop('use_case',None)
        request=BuildRequest.model_validate(reqdata)
        docs=query_documents(request)
        context='\n'.join(doc['text'] for doc in docs)
        with store.connection() as db:
            values=db.execute("""SELECT e.payload FROM records r JOIN extracts e ON e.record_key=r.record_key
                AND e.content_hash=r.content_hash AND e.configuration=%s
                WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.patient_id'))=%s AND r.archive_date=%s
                AND JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source'))=%s""",
                (s.fingerprint(),request.query_patient_id,request.query_anchor_time.date(),s.active_sources()[0])).fetchall()
        from clinical_matcher.models import ExtractedRecord
        indexed=[f for value in values for f in ExtractedRecord.model_validate_json(value[0]).facts]
        counts=Counter()
        for doc in docs:
            row=ArchiveRow(id=doc['document_id'],patient_id=request.query_patient_id,
                archive_date=datetime.fromisoformat(doc['document_time']).astimezone(ZoneInfo('Asia/Shanghai')).date(),
                source='external_query',fields={'progress_record':doc['text']})
            row.content_hash=digest(row.model_dump(exclude={'content_hash'}))
            async with asyncio.timeout(90):
                extracted=await extractor.extract(row)
            counts['documents']+=1
            counts['facts']+=len(extracted.facts)
            counts['focus_concepts']+=len(task_focus(extracted.facts,[]))
            counts['status_'+extracted.status]+=1
            for fact in extracted.facts:counts[fact.kind+'_'+fact.role]+=1
        outputs.append({'sample':result['sample'],'context_chars':len(context),'query':dict(counts),
            'indexed_facts_same_day':len(indexed),
            'indexed_quotes_present_in_context':sum(f.evidence.quote in context for f in indexed)})
    print(json.dumps({'results':outputs}),flush=True)

asyncio.run(main())
