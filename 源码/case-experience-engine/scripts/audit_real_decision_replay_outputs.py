"""Recover authoritative build outcomes and verify decision matrices from traces."""
from collections import Counter
import hashlib
import json
from pathlib import Path

root = Path(REPLAY_ROOT)
protocol = json.loads((root/'protocol.json').read_text())
expected_requests = {f'D{i:03d}' for i in range(1, protocol['requests']+1)}
counts, reasons, errors, statuses = Counter(), Counter(), Counter(), Counter()
rows = []
seen = set()
reason_labels = {
    '有来源依据的候选不足三位患者': 'source_candidate_count',
    '重排分数下限筛选后候选不足三位患者': 'rerank_score',
    '病例来源核验后不足三位患者': 'case_source_validation',
    '问题相关可比病例不足三位患者': 'applicability',
}

for checkpoint in sorted(root.glob('D*.result.json')):
    bookkeeping = json.loads(checkpoint.read_text())
    sample = bookkeeping['sample']
    if sample not in expected_requests or sample in seen:
        errors['unexpected_or_duplicate_request'] += 1
        continue
    seen.add(sample)
    traces = [path for path in (root/'traces').glob(sample+'_*') if (path/'response.json').is_file()]
    if len(traces) != 1:
        counts['requests_without_unique_build_response'] += 1
        continue
    trace = traces[0]
    response_path = trace/'response.json'
    output = json.loads(response_path.read_text())
    original = json.loads((root/(sample+'.request.private.json')).read_text())
    effective = json.loads((trace/'00_question.json').read_text())
    for field in ('request_id', 'query_patient_id', 'query_anchor_time', 'current_patient_key_context'):
        if original[field] != effective[field]:
            errors['changed_'+field] += 1
    if output['request_id'] != sample or output['trace_id'] != trace.name:
        errors['output_identity_mismatch'] += 1
    statuses[output['status']] += 1
    counts['recovered_bookkeeping_errors'] += bookkeeping['status'] == 'EXECUTION_ERROR'
    reason = output.get('reason', '')
    failure_path = trace/'failure.json'
    failure = json.loads(failure_path.read_text()) if failure_path.is_file() else {}
    if '没有抽取到可比较的临床问题' in str(failure.get('code','')):
        reason = 'no_comparable_query_problem'
    else:
        reason = reason_labels.get(reason, 'other_'+output['status'])
    reasons[reason] += 1
    applicability = trace/'04_applicability.json'
    checks = json.loads(applicability.read_text()) if applicability.is_file() else {'skipped':True}
    if isinstance(checks, list):
        eligible = {row['case_id'] for row in checks if row['usable'] and not row['fatal_mismatch']}
    elif isinstance(checks, dict) and checks.get('skipped') is True:
        eligible = set()
    else:
        errors['unexpected_applicability_shape'] += 1
        continue
    points = [point['id'] for point in output.get('decision_points', [])]
    episodes = output.get('decision_episodes', [])
    points_path = trace/'06_decision_points.json'
    generated = json.loads(points_path.read_text()).get('points', []) if points_path.is_file() else []
    generated_ids = {point['id'] for point in generated}
    if len(generated_ids) != len(generated) or not set(points) <= generated_ids:
        errors['decision_point_identity_mismatch'] += 1
    counts['generated_decision_points'] += len(generated)
    expected = {(point, case) for point in points for case in eligible}
    observed = [(episode['decision_point_id'], episode['case_id']) for episode in episodes]
    complete = bool(expected) and set(observed) == expected and len(observed) == len(expected)
    coverage_path = trace/'decision_episode_coverage.json'
    if coverage_path.is_file():
        coverage = json.loads(coverage_path.read_text())
        if coverage['expected'] != len(generated_ids)*len(eligible):
            errors['matrix_coverage_expected_mismatch'] += 1
        counts['failed_episode_batches'] += len(coverage['failed_batches'])
    if episodes and not complete:
        errors['published_incomplete_matrix'] += 1
    for episode in episodes:
        windows = episode['hour_windows']
        if set(windows) != {'6', '24', '48', '72'}:
            errors['missing_hour_window_slot'] += 1
        if episode['decision_time'] is None and any(window.get('missing') is not True for window in windows.values()):
            errors['hour_window_without_execution_time'] += 1
        if effective['analysis_scope'] == 'retrospective_summary' and episode['decision_time'] is not None:
            errors['summary_episode_with_precise_execution_time'] += 1
        if episode['record_status'] == 'NO_ACTION_RECORDED' and any(episode.get(key) for key in
                ('action_event_ref', 'non_action_event_ref', 'documented_reason')):
            errors['missing_action_treated_as_documented_decision'] += 1
    counts['actual_decision_points'] += len(points)
    counts['expected_matrix_rows'] += len(expected)
    counts['observed_matrix_rows'] += len(episodes)
    counts['complete_nonempty_matrices'] += complete
    counts['requests_with_unfinished_matrix'] += bool(generated_ids and eligible) and not complete
    counts['episodes_with_unknown_execution_time'] += sum(episode['decision_time'] is None for episode in episodes)
    rows.append({'sample':sample,'status':output['status'],'gate':reason,
                 'actual_decision_points':len(points),'comparable_case_keys':len(eligible),
                 'observed_matrix_rows':len(episodes),'complete_nonempty_matrix':complete,
                 'response_sha256':hashlib.sha256(response_path.read_bytes()).hexdigest()})
print(json.dumps({'status':'FAILED' if errors else 'CHECKED',
                  'all_checkpoints_present':seen == expected_requests,
                  'planned_requests':len(expected_requests),'completed_checkpoints':len(seen),
                  'build_statuses':dict(statuses),'gates':dict(reasons),'counts':dict(counts),
                  'errors':dict(errors),'rows':rows}))
