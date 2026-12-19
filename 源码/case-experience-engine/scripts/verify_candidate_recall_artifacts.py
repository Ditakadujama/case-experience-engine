"""Exercise the real candidate recall API and export its actual audit artifacts.

One preselected frozen query; no knowledge lookup or answer-quality claim.
The matcher startup hook is omitted because it interrupts shared live jobs.
"""
import asyncio
from collections import Counter
import csv
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys

sys.path.insert(0,MATCHER_STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
sys.path.insert(0,STAGE+'/src')
import httpx
from clinical_matcher.app import create_app as create_matcher
from clinical_matcher.config import Settings as MatcherSettings
from case_experience.adapters import MatcherClient
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.matcher_retriever import MatcherRetriever,query_documents
from case_experience.models import BuildRequest,Plan
from case_experience.run_manifest import export_run_manifest
from case_experience.summary_source import SummarySource

root=Path(__file__).resolve().parent
os.umask(0o077)
os.chdir('/data/case-experience-engine')
original=next((root.parent/'targeted-candidate-replay-v9/traces').glob('FROZEN_V9_Q031_*'))
settings=Settings.load().model_copy(update={'runs_dir':root/'traces'})
raw=json.loads((original/'00_question.json').read_text())
raw.pop('use_case',None)
raw.update(request_id='RECALL_ARTIFACTS_Q031',plan_token=None)
request=BuildRequest.model_validate(raw)
plan=Plan.model_validate_json((original/'01_case_plan.json').read_text())
trace=Trace(settings.runs_dir,request.request_id,settings)
trace.diagnostics={}
trace.save('00_original_question',raw)
trace.save('00_question',request)
trace.save('01_case_plan',plan)
snapshot=root.parent/'isolated-vector-snapshot-v1/index'
assert json.loads((snapshot.parent/'summary.json').read_text())['status']=='FINISHED'
matcher_settings=replace(MatcherSettings.load(Path('/data/clinical-trajectory-matcher')),
                         qdrant_path=snapshot,qdrant_url='')
protocol={'query':'Q031','experience_stage':STAGE,'matcher_stage':MATCHER_STAGE,
          'original_request_sha256':hashlib.sha256((original/'00_question.json').read_bytes()).hexdigest(),
          'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
          'real_models':True,'knowledge_calls':False,'scope':'normal recall producer and consumer only'}
recovery=globals().get('RECOVER_FROM')
if recovery:
    parent_trace=next((Path(recovery)/'traces').iterdir())
    assert json.loads((parent_trace/'00_question.json').read_text())==request.model_dump(mode='json')
    captured=parent_trace/'matcher_recall.json'
    saved_response=json.loads(captured.read_text())
    protocol.update(real_models=False,producer_used_real_models=True,
        captured_response_sha256=hashlib.sha256(captured.read_bytes()).hexdigest(),
        scope='saved actual producer response through normal consumer and artifact export; no repeated model calls')
    expected_payload={'query_patient_id':request.query_patient_id,'anchor_time':request.query_anchor_time.isoformat(),
        'analysis_scope':request.analysis_scope,'documents':query_documents(request),
        'excluded_patient_ids':request.excluded_patient_ids,'focus_terms':plan.focus,'top_k':20}
    class SavedMatcher:
        async def recall(self,payload):
            assert payload==expected_payload
            return saved_response
(root/'protocol.json').write_text(json.dumps(protocol,indent=2))


async def main():
    app=create_matcher(matcher_settings) if not recovery else None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app) if app else None,
            base_url='http://127.0.0.1',trust_env=False,timeout=settings.http_timeout_seconds) as http:
        retriever=MatcherRetriever(settings,SavedMatcher() if recovery else MatcherClient(settings,http),SummarySource(settings))
        async with asyncio.timeout(360):
            cases=await retriever.search(request,plan,trace)
    trace.save('recalled_past_cases',cases)
    response=json.loads((trace.path/'matcher_recall.json').read_text())
    audit=response['retrieval_audit']
    assert audit['status']=='COMPLETED' and set(audit['channels'])=={'vector','keyword','concept'}
    ids={row['case_id'] for row in audit['fusion']}
    assert len(ids)==len(audit['fusion'])==response['recalled']
    assert {row['case_id'] for row in response['alignment_audit']}==ids
    assert len(response['alignment_audit'])==len(ids)
    decisions=Counter(row['case_id'] for row in response['candidate_decisions'])
    assert set(decisions)==ids and set(decisions.values())=={1}
    for row in audit['fusion']:
        expected=sum(1/(60+item['rank']) for channel in audit['channels'].values()
                     for item in channel if item['case_id']==row['case_id'])
        assert abs(expected-row['score'])<1e-15
    for channel in audit['channels'].values():
        assert all(math.isfinite(row['raw_score']) for row in channel)
        assert len({row['case_id'] for row in channel})==len(channel)
    manifest=export_run_manifest(trace.path,settings,source_root=Path(STAGE))
    expected_files=['05_vector_hits.csv','05_bm25_hits.csv','05_concept_hits.csv','05_rrf.csv',
                    '06_alignment.json','06_anchor_candidates.csv','06_rejections.json']
    for name in expected_files:
        path=trace.path/name
        assert stat.S_IMODE(path.stat().st_mode)==0o600
        assert manifest['file_sha256'][name]==hashlib.sha256(path.read_bytes()).hexdigest()
    for channel,name in [('vector','05_vector_hits.csv'),('keyword','05_bm25_hits.csv'),('concept','05_concept_hits.csv')]:
        with (trace.path/name).open(newline='') as stream:rows=list(csv.DictReader(stream))
        assert len(rows)==len(audit['channels'][channel])
        assert [float(row['raw_score']) for row in rows]==[row['raw_score'] for row in audit['channels'][channel]]
    assert json.loads((trace.path/'06_alignment.json').read_text())==response['alignment_audit']
    steps={item['checkpoint']:item for item in manifest['checkpoints']}
    assert not steps['05']['uncollected_required_artifacts'] and not steps['06']['uncollected_required_artifacts']
    summary={'status':'VERIFIED','queries':1,'recalled':len(ids),'returned_cases':len(cases),
        'channel_counts':{name:len(rows) for name,rows in audit['channels'].items()},
        'alignment_records':len(response['alignment_audit']),
        'decision_counts':dict(Counter(row['reason'] for row in response['candidate_decisions'])),
        'private_artifacts_verified':len(expected_files),'rrf_recomputed_exact':True,
        'raw_score_csv_roundtrip_exact':True,'trace_id':trace.trace_id,
        'acceptance':manifest['acceptance'],'scope':protocol['scope']}
    (root/'summary.json').write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary),flush=True)


try:
    asyncio.run(main())
except Exception as exc:
    summary={'status':'FAILED','error_type':type(exc).__name__}
    (root/'summary.json').write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary),flush=True)
    raise
