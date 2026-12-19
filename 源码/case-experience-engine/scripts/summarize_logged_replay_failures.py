"""Report static failure categories from completed private replay artifacts."""
from collections import Counter
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_text())


base=Path('/data/.ce-remediation-20261111')
root=base/'logged-question-replay-v1'
summary=read(root/'summary.json')
assert summary['status']=='FINISHED' and summary['completed_questions']==116
reasons={
    '有来源依据的候选不足三位患者':'SOURCE_CANDIDATES',
    '重排分数下限筛选后候选不足三位患者':'RERANK_FLOOR',
    '病例来源核验后不足三位患者':'SOURCE_VALIDATION',
    '问题相关可比病例不足三位患者':'APPLICABILITY',
    '比较时点后、指定观察窗内有日期事件的病例不足三位患者':'FOLLOWUP',
    '有可追溯后续经验的病例不足三位患者':'EVIDENCE',
    '输出预算内无法保留至少三位患者的完整引用证据':'BUNDLE_BUDGET',
    '聚合未发现可信的增量经验':'NO_INCREMENT',
    '经验包超出精简输出预算，未向最终模型传递长病历':'BUNDLE_SIZE',
}
errors={'临时查询没有抽取到可比较的临床问题':'NO_QUERY_FOCUS',
        '临时查询的事实抽取失败；不能解释为没有相似病例':'QUERY_EXTRACTION'}
builds=Counter()
failed=Counter()
arm_failures=Counter()
guard_flags=Counter()
for path in root.glob('LQ*/question_result.json'):
    result=read(path.parent/'build_result.private.json')
    builds[result['status']]+=1
    trace=root/'traces'/result['trace_id']
    if result['status']=='NO_USABLE_CASE':
        failed[reasons.get(result['reason'],'OTHER_NO_USABLE')]+=1
    if result['status']=='FAILED':
        failure=read(trace/'failure.json') if (trace/'failure.json').exists() else {}
        code=failure.get('code','')
        label=next((label for text,label in errors.items() if text in code),None)
        failed[label or ('BUILD_'+failure.get('type','UNKNOWN'))]+=1
    for arm in 'ABCDE':
        value=read(path.parent/(arm+'_result.private.json'))
        if value['status']=='FAILED':
            arm_failures[value.get('failure_stage','UNKNOWN')+'/'+value.get('error_type','UNKNOWN')]+=1
        if value['status']=='UNVERIFIED':
            guard_flags.update(key for key,flag in value['guard'].items() if flag)
slice_root=base/'recent-comparable-slices-v1'
slice_failures=Counter()
approved_evidence={'经验项目未获准用于该经验类型','经验项目未通过该历史病例的可比性核验',
                   '没有问题相关的可追溯经验','经验缺少 Anchor 后真实事件，只有 Past 不能冒充后续经验',
                   '事件没有对应来源','病例证据引用不存在或跨病例','经验引用不存在',
                   '来源、治疗与事件未绑定','顶层证据引用遗漏'}
for path in slice_root.glob('S*.result.json'):
    result=read(path)
    if result['status']!='FAILED':
        continue
    candidates=[folder for folder in (slice_root/'traces').iterdir()
                if folder.name.startswith(result['sample']+'_')]
    assert len(candidates)==1
    failure=candidates[0]/'failure.json'
    code=read(failure).get('code') if failure.exists() else ''
    slice_failures[code if code in approved_evidence else result.get('error_type','UNKNOWN')]+=1
print(json.dumps({'status':'VERIFIED','questions':sum(builds.values()),'build_statuses':dict(builds),
                  'build_stop_categories':dict(failed),'arm_failure_stages_and_types':dict(arm_failures),
                  'unverified_guard_flags':dict(guard_flags),'new_slice_failure_categories':dict(slice_failures),
                  'patient_text_exported':False,'clinical_validation':False}))
