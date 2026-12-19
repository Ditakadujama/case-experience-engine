"""Compare observed build outcomes for the same questions across frozen runs."""
from collections import Counter
import json
from pathlib import Path


NO_CASE = {
    '有来源依据的候选不足三位患者': 'SOURCE_CANDIDATES',
    '重排分数下限筛选后候选不足三位患者': 'RERANK_FLOOR',
    '病例来源核验后不足三位患者': 'SOURCE_VALIDATION',
    '问题相关可比病例不足三位患者': 'APPLICABILITY',
    '比较时点后、指定观察窗内有日期事件的病例不足三位患者': 'FOLLOWUP',
    '有可追溯后续经验的病例不足三位患者': 'EVIDENCE',
    '输出预算内无法保留至少三位患者的完整引用证据': 'BUNDLE_BUDGET',
    '聚合未发现可信的增量经验': 'NO_INCREMENT',
    '经验包超出精简输出预算，未向最终模型传递长病历': 'BUNDLE_SIZE',
}


def read(path):
    return json.loads(path.read_bytes())


def gate(build, trace):
    status = build['status']
    if status == 'NO_USABLE_CASE':
        return NO_CASE.get(build['reason'], 'OTHER_NO_USABLE_CASE')
    if status == 'FAILED':
        path = trace / 'failure.json'
        if path.is_file():
            failure = read(path)
            code = failure.get('code', '')
            if '临时查询没有抽取到可比较的临床问题' in code:
                return 'NO_QUERY_FOCUS'
            if '临时查询的事实抽取失败' in code:
                return 'QUERY_EXTRACTION'
            if code.startswith('MATCHER_RECALL_FAILED:'):
                return 'MATCHER_JOB_FAILED'
        if '可比性判断模型输出未通过校验' in build['reason']:
            return 'APPLICABILITY_OUTPUT_REJECTED'
    return status


def audit(current, previous):
    outcomes = Counter()
    transitions = Counter()
    counts = Counter()
    for result_path in sorted(current.glob('LQ*_AUTO/result.json')):
        result = read(result_path)
        if 'error_type' in result:
            counts['runner_errors'] += 1
            continue
        sample = result['sample']
        answer = read(result_path.parent / 'answer.private.json')
        build = answer['experience']
        trace = current / 'traces' / answer['trace_id']
        request = read(trace / '00_original_question.json')
        old_build = read(previous / sample / 'build_result.private.json')
        old_trace = previous / 'traces' / old_build['trace_id']
        old_request = read(old_trace / '00_question.json')
        for key in ('doctor_question', 'query_patient_id', 'query_anchor_time'):
            assert request[key] == old_request[key]
        category = gate(build, trace)
        outcomes[category] += 1
        transitions[(gate(old_build, old_trace), category)] += 1
        counts['paired_questions'] += 1
        counts['changed_patient_context'] += (
            request['current_patient_key_context'] != old_request['current_patient_key_context'])
        counts['actual_recall_requests'] += (trace / 'matcher_recall_request.json').is_file()
        checkpoint = trace / '05_case_evidence.json'
        if checkpoint.is_file():
            rows = read(checkpoint)
            counts['slice_rows'] += len(rows) if isinstance(rows, list) else 0
        counts['published_with_case'] += result['enhanced'] and answer['status'] == 'READY'
    return {'status': 'VERIFIED_PAIRED_BUILD_GATES', 'counts': dict(counts),
            'current_build_gates': dict(outcomes),
            'transitions': [{'before': old, 'after': new, 'count': count}
                            for (old, new), count in sorted(transitions.items())],
            'scope': 'observed outcomes after combined changes; individual change effects not isolated'}


if __name__ == '__main__':
    print(json.dumps(audit(Path(REPLAY_ROOT), Path(PREVIOUS_ROOT))))
