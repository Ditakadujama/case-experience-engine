"""Capture normal transient extraction HTTP evidence for one frozen query.

The old recall request was not saved: reconstruction is labelled explicitly.
No candidate facts/vectors, knowledge calls, full recall or answers are produced.
"""
import asyncio
from collections import Counter
from dataclasses import replace
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,MATCHER_STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
sys.path.insert(0,STAGE+'/src')
from clinical_matcher.config import Settings as MatcherSettings
from clinical_matcher.store import Store
from clinical_matcher.providers import Providers
from clinical_matcher.models import ArchiveRow,ExperienceRecallRequest,digest
from clinical_matcher.extract import Extractor
from clinical_matcher.experience_recall import TransientExtracts,task_focus
from clinical_matcher.provider_audit import export_provider_audit,write_private_bytes
from case_experience.models import BuildRequest,Plan
from case_experience.matcher_retriever import query_documents
from case_experience.run_manifest import write_private


def load(path):return json.loads(path.read_text())


async def main():
    os.umask(0o077);os.chdir('/data/case-experience-engine')
    root=Path(__file__).resolve().parent
    original=root.parent/'logged-question-replay-v1/LQ024/build_result.private.json'
    response=load(original);assert response['status']=='FAILED'
    trace=root.parent/'logged-question-replay-v1/traces'/response['trace_id']
    source=trace/'00_question.json';plan_path=trace/'01_case_plan.json'
    originals={str(path):hashlib.sha256(path.read_bytes()).hexdigest() for path in (original,source,plan_path)}
    request=BuildRequest.model_validate(load(source));plan=Plan.model_validate(load(plan_path))
    payload={'query_patient_id':request.query_patient_id,'anchor_time':request.query_anchor_time.isoformat(),
        'analysis_scope':request.analysis_scope,'documents':query_documents(request),
        'excluded_patient_ids':request.excluded_patient_ids,'focus_terms':plan.focus,'top_k':20}
    recall=ExperienceRecallRequest.model_validate(payload)
    settings=MatcherSettings.load(Path('/data/clinical-trajectory-matcher'))
    selected=replace(settings,provider_audit_dir=root/'model_calls',provider_audit_run_id='LQ024_QUERY_CAPTURE_V1',concurrency=1)
    assert selected.fingerprint()==settings.fingerprint()
    protocol={'sample':'LQ024','source_files_sha256':originals,'experience_stage':STAGE,'matcher_stage':MATCHER_STAGE,
        'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'request_origin':'reconstructed from frozen BuildRequest/plan; actual old sent request was not retained',
        'old_http_request_or_response_reconstructed':False,'new_http_attempt_capture':True,
        'normal_extractor_used':True,'transient_facts_only':True,'candidate_fact_or_vector_writes':False,
        'knowledge_calls':False,'answer_generation':False,'clinical_validation':False,
        'component_timeout_seconds':420,'probe_concurrency':1}
    write_private(root/'protocol.json',protocol);write_private(root/'reconstructed_recall_request.private.json',payload)
    store=Store(selected);provider=Providers(selected,store)
    extractor=Extractor(selected,provider,TransientExtracts())
    extracted=[];rows=[]
    from zoneinfo import ZoneInfo
    for document in recall.documents:
        row=ArchiveRow(id=document.document_id,patient_id=recall.query_patient_id,
            archive_date=document.document_time.astimezone(ZoneInfo('Asia/Shanghai')).date(),source='external_query',
            fields={'progress_record':document.text},metadata={'analysis_scope':recall.analysis_scope,
                'query_document_provenance':document.model_dump(mode='json',exclude={'text'})})
        row.content_hash=digest(row.model_dump(exclude={'content_hash'}));rows.append(row)
    write_private(root/'query_rows.private.json',[row.model_dump(mode='json') for row in rows])
    failure=None
    try:
        async with asyncio.timeout(420):
            for row in rows:extracted.append(await extractor.extract(row))
    except Exception as exc:failure=type(exc).__name__
    write_private(root/'extraction_results.private.json',[item.model_dump(mode='json') for item in extracted])
    facts=[fact for item in extracted for fact in item.facts]
    write_private_bytes(root/'04_facts.jsonl',(''.join(fact.model_dump_json()+'\n' for fact in facts)).encode())
    focus=task_focus(facts,recall.focus_terms) if facts else []
    manifest=export_provider_audit(selected.provider_audit_dir,root/'export',run_id=selected.provider_audit_run_id)
    assert all(hashlib.sha256(Path(path).read_bytes()).hexdigest()==sha for path,sha in originals.items())
    complete_capture=manifest['calls']>0 and manifest['pending']==0
    report={'status':'CAPTURE_VERIFIED' if complete_capture else 'CAPTURE_INCOMPLETE',
        'sample':'LQ024','documents':len(rows),'finished_document_extractions':len(extracted),
        'extraction_statuses':dict(Counter(item.status for item in extracted)),
        'validated_fact_objects':len(facts),'fact_kinds':dict(Counter(fact.kind for fact in facts)),
        'clinical_problem_focus_count':len(focus),'http_attempt_records':manifest['calls'],
        'http_received_records':manifest['http_received'],'pending_records':manifest['pending'],
        'failure_type':failure,'original_files_unchanged':True,'index_fingerprint_unchanged':True,
        'query_fact_file_sha256':hashlib.sha256((root/'04_facts.jsonl').read_bytes()).hexdigest(),
        'export_manifest_sha256':hashlib.sha256((root/'export/04_provider_call_manifest.json').read_bytes()).hexdigest(),
        'request_origin':protocol['request_origin'],'candidate_fact_or_vector_writes':False,
        'upstream_clinical_database_writes':False,'normal_usage_and_model_cache_writes_possible':True,
        'full_recall_executed':False,'answer_generation_executed':False,'knowledge_calls':False,
        'clinical_validation':False,'scope':'normal transient query extraction and private raw HTTP capture/export only'}
    write_private(root/'summary.json',report);print(json.dumps(report),flush=True)


try:
    asyncio.run(main())
except Exception as exc:
    report={'status':'FAILED','error_type':type(exc).__name__,'clinical_validation':False}
    write_private(Path(__file__).resolve().parent/'summary.json',report)
    print(json.dumps(report),flush=True)
    raise SystemExit(1)
