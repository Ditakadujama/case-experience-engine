"""Aggregate observed decision gates from finished replay traces."""
from collections import Counter
import json
from pathlib import Path
import re

root = Path(REPLAY_ROOT)
revision = re.search(r'-v(\d+)$', root.name)[1]
gates = {
    '有来源依据的候选不足三位患者': 'source_candidate_count',
    '重排分数下限筛选后候选不足三位患者': 'rerank_score',
    '病例来源核验后不足三位患者': 'case_source_validation',
    '问题相关可比病例不足三位患者': 'applicability',
    '比较时点后、指定观察窗内有日期事件的病例不足三位患者': 'followup_events',
    '有可追溯后续经验的病例不足三位患者': 'traceable_future',
    '输出预算内无法保留至少三位患者的完整引用证据': 'evidence_output_budget',
    '聚合未发现可信的增量经验': 'no_incremental_experience',
    '经验包超出精简输出预算，未向最终模型传递长病历': 'bundle_output_budget',
}
numeric_fields = (
    'matcher_recalled_count', 'matcher_returned_count', 'matcher_local_source_rejected_count',
    'candidate_count', 'above_min_score_count', 'comparable_count',
)
totals = Counter()
rows = []
for path in sorted(root.glob('Q*.result.json')):
    outcome = json.loads(path.read_text())
    sample = outcome['sample']
    trace_dirs = list((root/'traces').glob(f'FROZEN_V{revision}_{sample}_*'))
    gate = 'trace_unavailable'
    model_failed_stages = []
    matcher_decisions = Counter()
    relations = Counter()
    applicability_cases = 0
    rejected_topic_evidence = 0
    if len(trace_dirs) == 1:
        trace = trace_dirs[0]
        response_path = trace/'response.json'
        response = json.loads(response_path.read_text()) if response_path.is_file() else {}
        reason = response.get('reason')
        failure_path = trace/'failure.json'
        failure_code = json.loads(failure_path.read_text()).get('code','') if failure_path.is_file() else ''
        gate = gates.get(reason, 'other_'+str(outcome.get('experience_status') or 'unknown'))
        if reason and '超时' in reason:
            gate = 'time_budget'
        elif reason and '没有抽取到可比较的临床问题' in reason:
            gate = 'no_comparable_query_problem'
        elif reason and '可比性判断模型输出未通过校验' in reason:
            gate = 'applicability_model_validation'
        if '临时查询的事实抽取失败' in failure_code:
            gate = 'query_fact_extraction_failed'
        elif '临时查询没有抽取到可比较的临床问题' in failure_code:
            gate = 'no_comparable_query_problem'
        matcher_path = trace/'matcher_recall.json'
        if matcher_path.is_file():
            matcher = json.loads(matcher_path.read_text())
            allowed_reasons = {'no_window','no_problem_or_trajectory_coverage','empty_alignment_path',
                               'outside_rerank_budget','outside_top_k','duplicate_patient',
                               'source_snapshot_unavailable','returned'}
            for decision in matcher.get('candidate_decisions', []):
                label = decision.get('reason')
                matcher_decisions[label if label in allowed_reasons else 'other'] += 1
        checks_path = trace/'04_applicability.json'
        if checks_path.is_file():
            checks = json.loads(checks_path.read_text())
            if isinstance(checks,list):
                applicability_cases = len(checks)
                for check in checks:
                    rejected_topic_evidence += len(check.get('source_validation_errors',[]))
                    for relation in check.get('topic_comparisons',[]):
                        label = relation.get('relation')
                        relations[label if label in {'MATCH','MISMATCH','UNKNOWN'} else 'other'] += 1
        for failure in trace.glob('model_*_failure.json'):
            stage = json.loads(failure.read_text()).get('stage')
            if stage and re.fullmatch(r'[a-zA-Z_]{1,40}',stage):
                model_failed_stages.append(stage)
    totals[gate] += 1
    counts = outcome.get('counts',{})
    rows.append({'sample':sample,'gate':gate,'answer_status':outcome['status'],
        'experience_status':outcome.get('experience_status'),
        'counts':{key:counts[key] for key in numeric_fields if type(counts.get(key)) in (int,float)},
        'model_failed_stages':model_failed_stages,'matcher_decisions':dict(matcher_decisions),
        'applicability_cases':applicability_cases,'relations':dict(relations),
        'rejected_topic_evidence':rejected_topic_evidence})
print(json.dumps({'queries':len(rows),'gates':dict(totals),'rows':rows},indent=2))
