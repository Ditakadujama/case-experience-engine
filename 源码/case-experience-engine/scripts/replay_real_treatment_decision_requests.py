"""Run the normal build API on all 20 frozen, documented action samples."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, STAGE + '/src')
import httpx
from case_experience.app import create_app
from case_experience.config import Settings
from case_experience.models import BuildRequest
from case_experience.run_manifest import export_run_manifest

root = Path(__file__).resolve().parent
os.umask(0o077)
os.chdir('/data/case-experience-engine')
source = Path('/data/.ce-remediation-20261111/documented-decision-reasons/sources.private.json')
samples = json.loads(source.read_text())
assert len(samples) == 20
assert len({str(item['source_row']['patient_id']) for item in samples}) == 20
settings = Settings.load().model_copy(update={'runs_dir':root/'traces', 'max_timeout_ms':300000})
scope = '20 recorded-action prompts through normal strict-recall build API in retrospective summary scope'
protocol = {'source_sha256':hashlib.sha256(source.read_bytes()).hexdigest(), 'candidate_stage':STAGE,
            'model_prompt_version':settings.public()['prompt_version'], 'scope':scope,
            'matcher':'existing live matcher API', 'requests':20, 'knowledge_retrieval':False,
            'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
(root/'protocol.json').write_text(json.dumps(protocol, indent=2))

requests = []
for number, item in enumerate(samples, 1):
    label = f'D{number:03d}'
    document, action, row = item['document'], item['action'], item['source_row']
    text, quote = document['text'], action['text']
    assert quote in text and text in row['operation_record']
    ref = document['source_refs'][0]
    assert str(row['id']) == ref['record_id']
    payload = BuildRequest(request_id=label, query_patient_id=str(row['patient_id']),
        query_anchor_time=document['occurred_at'], timeout_ms=300000,
        analysis_scope='retrospective_summary', retrieve_fixed_knowledge=False,
        doctor_question=('回顾与原文所记行动相关的历史病例治疗路径。目标行动原文为「'+quote+
                         '」。核对各可比病例实际实施、明确暂缓或未见实施记录的情况。'
                         '文书记录时间只用于比较，不当作精确实施时间。'),
        current_patient_key_context={'patient_summary':text, 'source_metadata':{'patient_summary':{
            'source_id':ref['source_id'], 'version':ref['version'],
            'available_time':document['occurred_at'], 'time_basis':'document_timestamp'}}})
    requests.append(payload)
    (root/(label+'.request.private.json')).write_text(payload.model_dump_json(indent=2))


async def main():
    app = create_app(settings)
    statuses = Counter()
    complete_matrices = 0
    total_rows = 0
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1', trust_env=False) as client:
        for req in requests:
            result = {'sample':req.request_id, 'status':'EXECUTION_ERROR'}
            try:
                async with asyncio.timeout(420):
                    response = await client.post('/case-experience/v1/build', json=req.model_dump(mode='json'))
                response.raise_for_status()
                output = response.json()
                trace = settings.runs_dir/output['trace_id']
                points = {point['id'] for point in output.get('decision_points', [])}
                episodes = output.get('decision_episodes', [])
                applicability = trace/'04_applicability.json'
                eligible = set()
                if applicability.is_file():
                    checks = json.loads(applicability.read_text())
                    if isinstance(checks, list):
                        eligible = {row['case_id'] for row in checks
                                    if row['usable'] and not row['fatal_mismatch']}
                    elif checks.get('skipped') is not True:
                        raise ValueError('Unexpected applicability checkpoint format')
                expected = {(point, case) for point in points for case in eligible}
                actual = [(episode['decision_point_id'], episode['case_id']) for episode in episodes]
                complete = bool(expected) and len(actual) == len(expected) and set(actual) == expected
                complete_matrices += complete
                total_rows += len(episodes)
                export_run_manifest(trace, settings, source_root=Path(STAGE))
                result.update(status=output['status'], trace_id=output['trace_id'],
                              actual_decision_points=len(points), comparable_case_keys=len(eligible),
                              expected_matrix_rows=len(expected), observed_matrix_rows=len(episodes),
                              complete_nonempty_matrix=complete,
                              record_statuses=dict(Counter(item['record_status'] for item in episodes)))
            except Exception as exc:
                result['error_type'] = type(exc).__name__
            statuses[result['status']] += 1
            (root/(req.request_id+'.result.json')).write_text(json.dumps(result, indent=2))
            print(json.dumps(result), flush=True)
    summary = {'status':'FINISHED', 'requests':len(requests), 'build_statuses':dict(statuses),
               'complete_nonempty_matrices':complete_matrices, 'observed_matrix_rows':total_rows, 'scope':scope}
    (root/'summary.json').write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary), flush=True)


asyncio.run(main())
