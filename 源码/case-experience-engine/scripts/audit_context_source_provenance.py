"""Validate all frozen real query contexts across both candidate schemas, no models."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,MATCHER_STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
sys.path.insert(0,EXPERIENCE_STAGE+'/src')
from clinical_matcher.models import ExperienceRecallRequest
from case_experience.models import BuildRequest
from case_experience.config import Settings
from case_experience.summary_source import SummarySource
from case_experience.matcher_retriever import query_documents

os.chdir('/data/case-experience-engine')
root=Path('/data/.ce-remediation-20261111/frozen-recall-ablation-v2')
cohort=json.loads((root/'cohort.private.json').read_text())
query_ids={item['query_case'] for item in cohort['queries']}
patients={}
for line in (root/'case_fact_snapshots.private.jsonl').open():
    row=json.loads(line)
    if row['case_id'] in query_ids:patients[row['case_id']]=row['patient_id']
source=SummarySource(Settings.load())
counts=Counter();rows=[]

async def main():
    for query in cohort['queries']:
        result={'sample':query['sample']}
        try:
            patient=patients[query['query_case']]
            timeline=await source.get(patient)
            original=source.get
            async def frozen_get(identifier):
                assert identifier==patient
                return timeline
            source.get=frozen_get
            try:raw=await source.context(patient,query['anchor_date']+'T00:00:00+08:00')
            finally:source.get=original
            request=BuildRequest.model_validate(raw)
            documents=query_documents(request)
            validated=ExperienceRecallRequest.model_validate({'query_patient_id':patient,
                'anchor_time':request.query_anchor_time,'analysis_scope':request.analysis_scope,
                'documents':documents,'excluded_patient_ids':[patient]})
            event_refs={event.event_id:event for event in timeline.events}
            assert documents
            for document in validated.documents:
                assert document.available_at is None and document.availability_basis=='summary_snapshot'
                assert document.source_id and document.source_version and document.snapshot_at
                assert document.document_time<=request.query_anchor_time
                assert document.source_version==timeline.events[0].source_refs[0].version
                for ref in document.source_segments:
                    event=event_refs[ref]
                    assert event.occurred_at==document.document_time
                    assert event.occurred_at<=request.query_anchor_time
                    assert event.source_refs[0].version==document.source_version
                counts['documents']+=1
                counts['documents_before_anchor']+=document.document_time<request.query_anchor_time
                counts['unknown_first_availability_explicit']+=document.available_at is None
                counts['source_segments_bound']+=len(document.source_segments)
            counts['contexts_valid']+=1
            result.update(status='VALID',documents=len(documents),first_availability='UNKNOWN',
                max_request_chars=len(request.model_dump_json()))
        except Exception as exc:
            counts['contexts_rejected']+=1
            result.update(status='REJECTED',type=type(exc).__name__)
        rows.append(result)
    print(json.dumps({'status':'FINISHED','queries':len(rows),'counts':dict(counts),'rows':rows,
        'cohort_sha256':hashlib.sha256((root/'cohort.private.json').read_bytes()).hexdigest(),
        'candidate_stages':{'experience':EXPERIENCE_STAGE,'matcher':MATCHER_STAGE},
        'model_calls':0,'scope':'real context provenance and cross-service schema validation; no clinical quality claim'},indent=2))

asyncio.run(main())
