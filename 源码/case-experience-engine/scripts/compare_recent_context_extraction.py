"""Paired normal query extraction for the first ten changed frozen inputs.

No recall index is opened, and transient facts are never candidate writes.
STAGE/MATCHER_STAGE are immutable candidate directories injected at launch.
"""
import asyncio
from collections import Counter
from dataclasses import replace
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0,MATCHER_STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
sys.path.insert(0,STAGE+'/src')
from clinical_matcher.config import Settings as MatcherSettings
from clinical_matcher.store import Store
from clinical_matcher.providers import Providers
from clinical_matcher.models import ArchiveRow,digest
from clinical_matcher.extract import Extractor
from clinical_matcher.experience_recall import TransientExtracts,task_focus
from clinical_matcher.provider_audit import export_provider_audit,write_private_bytes
from case_experience.config import Settings
from case_experience.models import BuildRequest
from case_experience.matcher_retriever import query_documents
from case_experience.summary_source import SummarySource,parse_summary,snapshot_proof
from case_experience.run_manifest import write_private


def read(path):return json.loads(path.read_text())


def summarize(root,status):
    results=[read(p) for p in root.glob('LQ*/result.json')]
    report={'status':status,'planned_pairs':10,'completed_pairs':len(results),
        'old_with_focus':sum(r['old']['focus_count']>0 for r in results),
        'new_with_focus':sum(r['new']['focus_count']>0 for r in results),
        'old_failed':sum(r['old']['status']!='FINISHED' for r in results),
        'new_failed':sum(r['new']['status']!='FINISHED' for r in results),
        'candidate_fact_or_vector_writes':False,'knowledge_calls':False,'clinical_validation':False,
        'scope':'paired transient extraction only, not matched cases or successful enhanced answers'}
    write_private(root/'summary.json',report);return report


async def main():
    os.umask(0o077);os.chdir('/data/case-experience-engine')
    root=Path(__file__).resolve().parent
    lock=(root/'runner.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    base=root.parent
    paths=[base/'logged-question-contexts-v1/cases.private.json',
           base/'logged-question-calendar-v1/summary_snapshots.private.json',
           base/'recent-recorded-date-contexts-v1/details.private.json']
    hashes={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    entries=read(paths[0]);snapshots=read(paths[1]);coverage=read(paths[2])
    improved={r['sample'] for r in coverage if r['new_fully_included']>r['old_fully_included']}
    selected=[e for e in entries if e['sample'] in improved][:10]
    assert len(selected)==10
    protocol={'selected_samples':[e['sample'] for e in selected],
        'selection':'first 10 frozen corpus entries with more full source spans, independent of answers or focus outcomes',
        'source_sha256':hashes,'experience_stage':STAGE,'matcher_stage':MATCHER_STAGE,
        'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'query_focus_terms':[],'focus_basis':'normal task_focus fallback to observed problems; question words never become facts',
        'condition_order':['old','new'],'condition_timeout_seconds':420,'concurrency':1,
        'clinical_validation':False,'index_opened':False,'knowledge_calls':False}
    if (root/'protocol.json').exists():assert read(root/'protocol.json')==protocol
    else:write_private(root/'protocol.json',protocol)
    source=SummarySource(Settings.load())
    ms=MatcherSettings.load(Path('/data/clinical-trajectory-matcher'))
    for entry in selected:
        directory=root/entry['sample'];directory.mkdir(mode=0o700,exist_ok=True)
        if (directory/'result.json').exists():continue
        old=BuildRequest.model_validate(entry['request'])
        record=dict(snapshots[entry['summary_snapshot_key']]['row'])
        for key in ('generated_at','created_at','updated_at'):
            if record[key] is not None:record[key]=datetime.fromisoformat(record[key])
        assert snapshot_proof(record)==snapshots[entry['summary_snapshot_key']]['proof']
        timeline=parse_summary(record)
        async def get(patient_id):
            assert patient_id==timeline.patient_id
            return timeline
        source.get=get
        rebuilt=BuildRequest.model_validate(await source.context(old.query_patient_id,old.query_anchor_time.isoformat()))
        new=old.model_copy(update={'current_patient_key_context':rebuilt.current_patient_key_context})
        pair={}
        for label,req in (('old',old),('new',new)):
            output=directory/(label+'_result.json')
            if output.exists():pair[label]=read(output);continue
            private=directory/label;private.mkdir(mode=0o700,exist_ok=False)
            write_private(private/'00_request.json',req.model_dump(mode='json'))
            run_id=root.name+'_'+entry['sample']+'_'+label
            configured=replace(ms,concurrency=1,provider_audit_dir=private/'model_calls',provider_audit_run_id=run_id)
            assert configured.fingerprint()==ms.fingerprint()
            store=Store(configured);providers=Providers(configured,store)
            extractor=Extractor(configured,providers,TransientExtracts())
            docs=query_documents(req);rows=[];extractions=[];failure=None
            for document in docs:
                row=ArchiveRow(id=document['document_id'],patient_id=req.query_patient_id,
                    archive_date=datetime.fromisoformat(document['document_time']).astimezone(ZoneInfo('Asia/Shanghai')).date(),
                    source='external_query',fields={'progress_record':document['text']},
                    metadata={'analysis_scope':req.analysis_scope,
                              'query_document_provenance':{k:v for k,v in document.items() if k!='text'}})
                row.content_hash=digest(row.model_dump(exclude={'content_hash'}));rows.append(row)
            write_private(private/'query_rows.private.json',[r.model_dump(mode='json') for r in rows])
            try:
                async with asyncio.timeout(420):
                    for row in rows:extractions.append(await extractor.extract(row))
            except Exception as exc:failure=type(exc).__name__
            facts=[f for extraction in extractions for f in extraction.facts]
            focus=task_focus(facts,[])
            write_private(private/'extractions.private.json',[e.model_dump(mode='json') for e in extractions])
            write_private_bytes(private/'04_facts.jsonl',(''.join(f.model_dump_json()+'\n' for f in facts)).encode())
            write_private(private/'focus.private.json',focus)
            manifest=export_provider_audit(configured.provider_audit_dir,private/'export',run_id=run_id)
            result={'status':'FINISHED' if failure is None and all(e.status!='failed' for e in extractions) else 'FAILED',
                'documents':len(rows),'completed_extractions':len(extractions),'failure_type':failure,
                'extraction_statuses':dict(Counter(e.status for e in extractions)),
                'facts':len(facts),'fact_kinds':dict(Counter(f.kind for f in facts)),'focus_count':len(focus),
                'http_attempts':manifest['calls'],'pending_http':manifest['pending'],
                'facts_sha256':hashlib.sha256((private/'04_facts.jsonl').read_bytes()).hexdigest()}
            write_private(output,result);pair[label]=result
        write_private(directory/'result.json',pair);summarize(root,'RUNNING')
    assert hashes=={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    print(json.dumps(summarize(root,'FINISHED')),flush=True)


if __name__=='__main__':
    try:asyncio.run(main())
    except Exception as exc:
        import traceback
        write_private(Path(__file__).resolve().parent/'runner_failure.json',{'type':type(exc).__name__,
            'frames':[{'file':Path(f.filename).name,'line':f.lineno,'function':f.name}
                      for f in traceback.extract_tb(exc.__traceback__)]})
        raise SystemExit(1)
