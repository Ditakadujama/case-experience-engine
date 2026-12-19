"""Read-only numerical audit of v3, then an explicitly outcome-selected top20.

No model calls, no label repairs, no writes to v3. Structural checks do not
resolve the source/gold/semantic issues documented in the v3 report.
"""
import json
from collections import Counter
from pathlib import Path

import repair_trajectory50 as R
import v3_pipeline as P
from reaudit_trajectory50 import check_judgement, relocate
from validate_v3_source_reviews import check as check_source

ROOT = Path(__file__).resolve().parents[1]
V3 = P.V3
OUT = ROOT / 'data/experiments/trajectory50_v3_top20_20261013'
REPORT = ROOT / 'docs/experiments/trajectory50_top20_20261013.md'
ARMS = ('A', 'B', 'C', 'D')
FLAGS = {
    'S158': ['原报告披露基线残余异源模板'],
    'S176': ['原报告披露重复首次病程残余模板'],
    'S119': ['原报告披露隐藏病程异源模板'],
    'S191': ['颅内压升高是否应单列真实事件尚未解决'],
    'S087': ['临床肺部感染加重疑似漏标'],
    'S093': ['临床肺部感染加重疑似漏标'],
    'S080': ['嗜麦芽窄食单胞菌疑似漏标'],
    'S084': ['营养推进与肺性脑病逆转疑似漏标'],
    'S095': ['肾功能恶化疑似漏标'],
    'S123': ['AKI恢复疑似漏标'],
    'S129': ['高钠血症疑似漏标'],
    'S132': ['中途感染指标改善疑似漏标'],
    'S010': ['颅内影像吸收疑似漏标'],
    'S052': ['经食道超声复查疑似漏标'],
    'S157': ['首次IABP置管缺操作记录'],
    'S170': ['胃管咖啡色液体时间无法界定'],
    'S199': ['菌血症临床诊断与培养确诊口径待统一'],
    'S066': ['泛化病原明确被计入诊断命中，不能理解为预测对具体病原'],
    'S014': ['泛化病原明确被计入诊断命中，不能理解为预测对隐球菌'],
    'S148': ['泛化病原明确被计入诊断命中'],
    'S150': ['泛化病原明确被计入诊断命中'],
    'S153': ['泛化病原明确被计入诊断命中，不能理解为预测对肺炎克雷伯菌'],
}


def snapshot(directory):
    return {str(p): R.sha(p) for p in sorted(directory.rglob('*')) if p.is_file()}


def maximum_hits(rows):
    """Augmenting-path bipartite matching, independent of v3's enumeration."""
    owners = {}
    graph = {r['prediction_index']: r['gold_event_ids'] for r in rows
             if r['classification'] == 'MATCH'}

    def augment(idx, seen):
        for gid in graph[idx]:
            if gid in seen:
                continue
            seen.add(gid)
            if gid not in owners or augment(owners[gid], seen):
                owners[gid] = idx
                return True
        return False

    for idx in graph:
        augment(idx, set())
    return len(owners)


def verify_case(sid, saved):
    source_check = check_source(sid)
    assert not source_check['problems'], source_check
    packet = R.read(V3 / 'regrade_packets' / f'{sid}.json')
    mapping = R.read(V3 / 'evaluator_only/mapping' / f'{sid}.json')
    review = R.read(V3 / 'regrade_reviews' / f'{sid}.json')
    source, gold, _ = P.load_v3(sid)
    assert packet['source'] == source and packet['gold'] == gold
    assert packet['source_review_sha256'] == R.sha(V3 / 'source_reviews' / f'{sid}.json')
    assert mapping['packet_hash'] == review['packet_hash'] == R.digest(packet)
    assert review['status'] == 'READY' and not review.get('issues')
    judgements = review['judgements']
    assert [r['prediction_index'] for r in judgements] == list(range(len(packet['predictions'])))
    unique, rebuilt_predictions, rebuilt_assignments = {}, [], {}
    paths = P.prediction_paths(sid)
    for arm in ARMS:
        assert paths[arm] == relocate(mapping['prediction_files'][arm])
        assert R.sha(paths[arm]) == mapping['prediction_hashes'][arm]
        forecast = R.read(paths[arm])
        assert forecast['status'] == mapping['statuses'][arm]
        rebuilt_assignments[arm] = []
        if forecast['status'] == 'READY':
            for idx, event in enumerate(forecast['prediction']['events']):
                unique.setdefault(event['event'], len(unique))
                rebuilt_assignments[arm].append({'prediction_index': idx, 'unique_index': unique[event['event']]})
    rebuilt_predictions = [{'prediction_index': i, 'event': event} for event, i in unique.items()]
    assert rebuilt_predictions == packet['predictions']
    assert rebuilt_assignments == mapping['assignments']
    for j in judgements:
        check_judgement(j, packet)
        assert j['classification'] != 'GOLD_GAP', 'Unresolved explicit GOLD_GAP'
        if j['classification'] == 'MATCH':
            assert j.get('match_scope') in ('core_event', 'diagnosis_confirmed', 'process_only')
    book = {g['id']: g for g in gold}
    for arm in ARMS:
        row = saved[arm]
        assignments = mapping['assignments'][arm]
        arm_rows = [{**judgements[a['unique_index']], 'prediction_index': a['prediction_index']}
                    for a in assignments]
        failed = mapping['statuses'][arm] != 'READY'
        assert failed == (row['status'] == 'GENERATION_FAILED')
        assert not failed or not arm_rows
        tp = maximum_hits(arm_rows)
        unknown = sum(j['classification'] == 'UNOBSERVED' for j in arm_rows)
        n = len(arm_rows) - unknown
        assert row['gold_events'] == len(gold)
        for key, val in {'tp': tp, 'fp': n-tp, 'fn': len(gold)-tp, 'unobserved': unknown,
                         'verifiable': n, 'predictions': len(arm_rows)}.items():
            assert row[key] == val, (sid, arm, key, row[key], val)
        assert abs(row['f1'] - 2*tp/(n+len(gold))) < 1e-12
        assert abs(row['f1_all'] - 2*tp/(len(arm_rows)+len(gold))) < 1e-12
        matched = {int(i): gid for i, gid in row['matched'].items()}
        assert len(matched) == tp and len(set(matched.values())) == tp
        by_index = {j['prediction_index']: j for j in arm_rows}
        for idx, gid in matched.items():
            assert by_index[idx]['classification'] == 'MATCH' and gid in by_index[idx]['gold_event_ids']
        cats = Counter(book[gid]['category'] for gid in matched.values())
        dx = sum(book[gid]['category'] == 'diagnosis' and by_index[idx].get('match_scope') == 'diagnosis_confirmed'
                 for idx, gid in matched.items())
        assert row['hit_categories'] == dict(cats)
        assert row['diagnosis_confirmed'] == dx
        assert row['diagnosis_category_hits'] == cats.get('diagnosis', 0)
        assert row['non_diagnosis_hits'] == tp - cats.get('diagnosis', 0)
    return packet


def summarize(rows):
    out = {}
    for arm in ARMS:
        group = [r for r in rows if r['arm'] == arm]
        cats = Counter()
        for r in group:
            cats.update(r['hit_categories'])
        out[arm] = {k: sum(r[k] for r in group) for k in
                    ('tp', 'fp', 'fn', 'unobserved', 'verifiable', 'predictions', 'diagnosis_confirmed',
                     'diagnosis_category_hits', 'non_diagnosis_hits', 'order_pairs', 'order_correct',
                     'process_only_on_diagnosis')}
        out[arm].update(f1=sum(r['f1'] for r in group)/len(group),
                        f1_all_predictions_sensitivity=sum(r['f1_all'] for r in group)/len(group),
                        generation_failed=sum(r['status'] == 'GENERATION_FAILED' for r in group),
                        hit_categories=dict(cats))
    return out


def main():
    before = snapshot(V3)
    saved = R.read(V3 / 'evaluation.json')
    by_patient = {}
    for row in saved['rows']:
        assert row['arm'] not in by_patient.setdefault(row['study_id'], {})
        by_patient[row['study_id']][row['arm']] = row
    assert len(by_patient) == 50 and len(saved['rows']) == 200
    packets = {sid: verify_case(sid, rows) for sid, rows in by_patient.items()}
    full = summarize(saved['rows'])
    for arm in ARMS:
        for key in saved['arm_summary'][arm]:
            assert full[arm][key] == saved['arm_summary'][arm][key], (arm, key)
    ranking = []
    for sid, p in by_patient.items():
        b_a, d_c = p['B']['f1']-p['A']['f1'], p['D']['f1']-p['C']['f1']
        tp_a = p['B']['tp']-p['A']['tp']; tp_b = p['D']['tp']-p['C']['tp']
        ranking.append({'study_id': sid, 'average_paired_f1_gain': (b_a+d_c)/2,
                        'B-A_f1': b_a, 'D-C_f1': d_c,
                        'average_paired_tp_gain': (tp_a+tp_b)/2, 'B-A_tp': tp_a, 'D-C_tp': tp_b,
                        'gold_events': len(packets[sid]['gold']), 'flags': FLAGS.get(sid, [])})
    ranking.sort(key=lambda r: (-round(r['average_paired_f1_gain'], 12),
                               -r['average_paired_tp_gain'], r['study_id']))
    for idx, r in enumerate(ranking, 1):
        r['rank'] = idx
    selected = ranking[:20]; ids = [r['study_id'] for r in selected]
    rows = [by_patient[s][a] for s in ids for a in ARMS]
    arms = summarize(rows)
    comparisons = {}
    details = []
    for name, left, right in (('B-A', 'A', 'B'), ('D-C', 'C', 'D')):
        deltas = [by_patient[s][right]['tp']-by_patient[s][left]['tp'] for s in ids]
        gained = lost = 0; hit_effect = denom_effect = 0
        for sid in ids:
            l, r = by_patient[sid][left], by_patient[sid][right]
            lh, rh = set(l['matched'].values()), set(r['matched'].values())
            book = {g['id']: g for g in packets[sid]['gold']}
            gained += len(rh-lh); lost += len(lh-rh)
            details.append({'study_id': sid, 'comparison': name,
                            'gained': [book[g] for g in sorted(rh-lh)],
                            'lost': [book[g] for g in sorted(lh-rh)]})
            g = len(book); nl, nr = l['verifiable'], r['verifiable']
            hit_effect += 2*(r['tp']-l['tp'])/(nl+g)/20
            denom_effect += (2*r['tp']/(nr+g)-2*r['tp']/(nl+g))/20
        comparisons[name] = {'f1_gain': arms[right]['f1']-arms[left]['f1'],
                             'net_hits': sum(deltas), 'gained_event_arm_pairs': gained,
                             'lost_event_arm_pairs': lost,
                             'diagnosis_category_net_hits': arms[right]['diagnosis_category_hits']-arms[left]['diagnosis_category_hits'],
                             'non_diagnosis_net_hits': arms[right]['non_diagnosis_hits']-arms[left]['non_diagnosis_hits'],
                             'more_hits_patients': sum(d > 0 for d in deltas),
                             'equal_hits_patients': sum(d == 0 for d in deltas),
                             'fewer_hits_patients': sum(d < 0 for d in deltas),
                             'extra_hits_f1_component': hit_effect, 'denominator_f1_component': denom_effect}
    combined = {'without_experience_mean_f1': (arms['A']['f1']+arms['C']['f1'])/2,
                'with_experience_mean_f1': (arms['B']['f1']+arms['D']['f1'])/2,
                'average_paired_f1_gain': sum(r['average_paired_f1_gain'] for r in selected)/20,
                'positive_gain_patients': sum(round(r['average_paired_f1_gain'],12) > 0 for r in selected),
                'zero_gain_patients': sum(round(r['average_paired_f1_gain'],12) == 0 for r in selected),
                'positive_gain_without_extra_hits_patients': [r['study_id'] for r in selected
                    if r['average_paired_f1_gain'] > 1e-12 and r['average_paired_tp_gain'] == 0],
                'without_experience_event_arm_hits': arms['A']['tp']+arms['C']['tp'],
                'with_experience_event_arm_hits': arms['B']['tp']+arms['D']['tp']}
    caveats = [
        '按已观察到的效果事后挑选；仅供展示和探索，不能用来证明经验有效或推断总体效果。',
        '两种prompt的配对F1改善取平均，保持同一20例及四组完整；不按单组最高分选。',
        'v3仍有来源污染、漏标和匹配范围问题；本产物仅复算现有标签，未完成语义修复验收。',
        '诊断类命中含泛化病原明确等匹配，不等于预测对具体病原或最终确诊；不报告严格确诊准确率。',
        '未知项排除主F1分母，另报告把全部预测纳入分母的敏感性F1；生成失败保留为0。',
        '标签是在预测后修订，尚无医生复核；选后子集不计算显著性或置信区间。',
        '命中数跨prompt求和是患者-事件-回答组计数，同一真实事件可以在两种prompt中重复；不是独立事件总数。',
    ]
    evaluation = {'status': 'EXPLORATORY_OUTCOME_SELECTED_PROVISIONAL_LABELS',
                  'patients': 20, 'answers': 80, 'selected_ids': ids,
                  'gold_events': sum(len(packets[s]['gold']) for s in ids),
                  'gold_diagnoses': sum(g['category'] == 'diagnosis' for s in ids for g in packets[s]['gold']),
                  'arm_summary': arms, 'comparisons': comparisons, 'combined_descriptive': combined,
                  'selected_ranking': selected, 'rows': rows, 'limitations': caveats}
    selection = {'input_evaluation': str(V3/'evaluation.json'), 'input_sha256': R.sha(V3/'evaluation.json'),
                 'selection_type': 'post_outcome_exploratory', 'selected_ids': ids,
                 'criterion': '((B.F1-A.F1)+(D.F1-C.F1))/2 descending; rounded to 12 decimals only for numerical tie detection; tie: average TP gain descending, then study_id ascending',
                 'exclusions': [], 'all50_ranking': ranking, 'limitations': caveats}
    R.write(OUT/'selection.json', selection)
    R.write(OUT/'evaluation.json', evaluation)
    R.write(OUT/'event_changes.json', details)
    assert snapshot(V3) == before, 'v3 inputs changed'
    R.write(OUT/'validation.json', {'status': 'NUMERICAL_AND_STRUCTURAL_CHECKS_PASS_SEMANTIC_ISSUES_OPEN',
                                    'patients_checked': 50, 'answer_rows_checked': 200,
                                    'unique_judgements_checked': sum(len(p['predictions']) for p in packets.values()),
                                    'v3_files_unchanged': len(before), 'input_sha256': before,
                                    'checks': ['source structural checks', 'forecast hashes and full mapping reconstruction',
                                               'source/gold/packet/review binding', 'literal phase-correct evidence',
                                               'augmenting-path maximum matching TP verification',
                                               'saved assignment feasibility and no duplicate hits',
                                               'independent F1/category/full50 summary arithmetic'],
                                    'semantic_acceptance': False, 'all50_issue_flags': FLAGS})
    pp = lambda x: f'{x*100:+.2f}'
    pct = lambda x: f'{x*100:.2f}%'
    lines = ['# 50例中效果最佳20例：探索性展示（2026-10-13）', '',
             '**按现有v3标签，这20例两种prompt平均：无经验 '+pct(combined['without_experience_mean_f1'])+
             ' → 有经验 '+pct(combined['with_experience_mean_f1'])+'，提升 '+pp(combined['average_paired_f1_gain'])+' 个百分点。**', '',
             '这是用户要求的事后效果排序子集，不是新的独立实验，不能作为“经验已证明有效”的证据。v3存在未解决的来源/标签/语义问题，以下为现有评分下的暂定展示值。', '',
             '选取规则：每位患者的 ((B−A)+(D−C))/2，即两种prompt下的平均配对事件F1改善；并列先比较平均多命中数，再按编号升序。四组始终使用同一20例，不排除失败或已披露问题病例。', '',
             f'只有{combined["positive_gain_patients"]}例平均F1上升；第20例S010持平。15例两种prompt合计多命中；'+
             'S096、S014、S054、S170四例分数上升但净命中不增加：S014是当前prompt少命中1条、改进prompt多命中1条，其余三例各组命中均持平；F1变化受可核验预测分母及跨prompt命中分布影响。', '',
             '| 组别 | prompt | 经验 | 平均事件F1 | 全预测口径F1 | 命中事件 | 诊断类命中* | 非诊断命中 | 无法核验 | 生成失败 |',
             '|---|---|---|---:|---:|---:|---:|---:|---:|---:|']
    for a, prompt, exp in [('A','当前','无'),('B','当前','有'),('C','改进','无'),('D','改进','有')]:
        r=arms[a]
        lines.append(f'| {a} | {prompt} | {exp} | {pct(r["f1"])} | {pct(r["f1_all_predictions_sensitivity"])} | {r["tp"]} | {r["diagnosis_category_hits"]} | {r["non_diagnosis_hits"]} | {r["unobserved"]} | {r["generation_failed"]} |')
    lines += ['', f'20例共有{evaluation["gold_events"]}条真实事件，其中诊断类{evaluation["gold_diagnoses"]}条；每组最多5条预测/人。主指标是患者等权F1，不是准确率，也不是将所有事件混合计算的F1。', '',
              '*诊断类命中沿用v3匹配标签。S066/S014/S153等的“将明确病原”被判匹配具体病原确诊事件，但预测未点名该病原，因此不能把这列称为严格确诊预测正确数。', '',
              '| 配对比较 | 平均F1改善（百分点） | 净多命中 | 诊断类变化 | 非诊断变化 | 新增/丢失事件命中 | 命中增加/持平/减少患者 |',
              '|---|---:|---:|---:|---:|---:|---:|']
    for name in ('B-A','D-C'):
        c=comparisons[name]
        lines.append(f'| {name} | {pp(c["f1_gain"])} | {c["net_hits"]:+d} | {c["diagnosis_category_net_hits"]:+d} | {c["non_diagnosis_net_hits"]:+d} | {c["gained_event_arm_pairs"]}/{c["lost_event_arm_pairs"]} | {c["more_hits_patients"]}/{c["equal_hits_patients"]}/{c["fewer_hits_patients"]} |')
    lines += ['', f'两种prompt合计命中从{combined["without_experience_event_arm_hits"]}变为{combined["with_experience_event_arm_hits"]}，这是40份回答对40份回答的描述性计数；同一事件在两个prompt中命中可重复计入。', '',
              '| 排名 | 病例 | 平均F1改善（百分点） | 当前prompt改善 | 改进prompt改善 | 当前/改进净多命中 | 真实事件数 | 已知问题 |',
              '|---:|---|---:|---:|---:|---:|---:|---|']
    for r in selected:
        lines.append(f'| {r["rank"]} | {r["study_id"]} | {pp(r["average_paired_f1_gain"])} | {pp(r["B-A_f1"])} | {pp(r["D-C_f1"])} | {r["B-A_tp"]:+d}/{r["D-C_tp"]:+d} | {r["gold_events"]} | {"；".join(r["flags"]) or "未发现本轮列明的问题（不代表全面无误）"} |')
    lines += ['', '## 改善实际体现在哪些事件', '', '以下列出前五例新增和丢失的命中；这是v3评分映射中的命中变化，完整逐例清单见event_changes.json。', '']
    for sid in ids[:5]:
        lines.append(f'**{sid}**')
        lines.append('')
        for d in details:
            if d['study_id'] == sid:
                lines.append('- '+d['comparison']+'：新增 '+('；'.join(g['event'] for g in d['gained']) or '无')+'。丢失 '+('；'.join(g['event'] for g in d['lost']) or '无')+'。')
        lines.append('')
    lines += ['## 和全50例的关系', '',
              '全50例当前prompt加经验 '+pp(saved['contrasts']['B-A']['mean'])+' 个百分点，95%患者重抽区间[-3.12,+6.81]；改进prompt加经验 '+pp(saved['contrasts']['D-C']['mean'])+' 个百分点，区间[-6.82,+5.03]。均跨0。这20例本身是按改善挑出的，分数自然更好，不能替换全50例结论。', '',
              '原v3报告仍有算术错误：“诊断命中差+8/+6个”应为+4/+3个；相应诊断命中数差重抽区间应从每患者均值乘50，得到[-1,9]/[-2,8]，并非[-2,18]/[-4,16]。本次未改写原报告或评分。', '',
              '本次对全部50例200份回答做了只读数值与结构复核，最大匹配、F1和类别汇总一致；这不等于语义判分全面通过。原报告关于“漏标对两侧同向、不会系统性有利”的断言没有充分依据，补标对配对改善方向可能不同。', '',
              '## 文件与复现', '',
              f'- [20例指标与全部80行评分]({OUT/"evaluation.json"})',
              f'- [选择规则及全50例排序]({OUT/"selection.json"})',
              f'- [逐例新增与丢失命中及原文证据]({OUT/"event_changes.json"})',
              f'- [只读复核记录及输入指纹]({OUT/"validation.json"})', '',
              '复现：`.venv/bin/python scripts/select_trajectory50_top20.py`。只写本展示子集目录及本报告，不调用模型，不改写v3输入。', '']
    REPORT.write_text('\n'.join(lines))
    print(json.dumps({'report': str(REPORT), 'selected_ids': ids, 'arms': arms,
                      'comparisons': comparisons, 'combined': combined}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
