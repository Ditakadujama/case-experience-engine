"""Extend the frozen top20 ranking to top30 without changing prior outputs."""
import json
from pathlib import Path

import repair_trajectory50 as R
from select_trajectory50_top20 import ARMS, ROOT, V3, snapshot, summarize

TOP20 = ROOT / 'data/experiments/trajectory50_v3_top20_20261013'
OLD_REPORT = ROOT / 'docs/experiments/trajectory50_top20_20261013.md'
OUT = ROOT / 'data/experiments/trajectory50_v3_top30_20261013'
REPORT = ROOT / 'docs/experiments/trajectory50_top30_20261013.md'


def main():
    preserved = {**snapshot(TOP20), str(OLD_REPORT): R.sha(OLD_REPORT)}
    selection20 = R.read(TOP20/'selection.json')
    evaluation20 = R.read(TOP20/'evaluation.json')
    validation20 = R.read(TOP20/'validation.json')
    assert R.sha(V3/'evaluation.json') == selection20['input_sha256']
    current = snapshot(V3)
    assert current == validation20['input_sha256'], 'v3 changed since the top20 numerical audit'
    ranking = selection20['all50_ranking']
    assert len(ranking) == 50 and len({r['study_id'] for r in ranking}) == 50
    assert ranking == sorted(ranking, key=lambda r: (-round(r['average_paired_f1_gain'], 12),
                                                    -r['average_paired_tp_gain'], r['study_id']))
    selected = ranking[:30]
    ids = [r['study_id'] for r in selected]
    assert ids[:20] == evaluation20['selected_ids']
    saved = R.read(V3/'evaluation.json')
    bp = {}
    for row in saved['rows']:
        bp.setdefault(row['study_id'], {})[row['arm']] = row
    for r in ranking:
        p = bp[r['study_id']]
        assert abs(r['average_paired_f1_gain'] - (p['B']['f1']-p['A']['f1']+p['D']['f1']-p['C']['f1'])/2) < 1e-12
    rows = [bp[s][a] for s in ids for a in ARMS]
    for r in rows:
        assert abs(r['f1']-2*r['tp']/(r['verifiable']+r['gold_events'])) < 1e-12
    arms = summarize(rows)
    packets = {s: R.read(V3/'regrade_packets'/f'{s}.json') for s in ids}
    comparisons, details = {}, []
    for name, left, right in [('B-A','A','B'), ('D-C','C','D')]:
        gained = lost = 0
        delta = []
        for s in ids:
            l, r = bp[s][left], bp[s][right]
            lh, rh = set(l['matched'].values()), set(r['matched'].values())
            book = {g['id']: g for g in packets[s]['gold']}
            delta.append(r['tp']-l['tp'])
            gained += len(rh-lh); lost += len(lh-rh)
            details.append({'study_id': s, 'comparison': name,
                            'gained': [book[g] for g in sorted(rh-lh)],
                            'lost': [book[g] for g in sorted(lh-rh)]})
        assert gained-lost == sum(delta)
        comparisons[name] = {'f1_gain': arms[right]['f1']-arms[left]['f1'],
                             'net_hits': sum(delta), 'gained_event_arm_pairs': gained,
                             'lost_event_arm_pairs': lost,
                             'diagnosis_category_net_hits': arms[right]['diagnosis_category_hits']-arms[left]['diagnosis_category_hits'],
                             'non_diagnosis_net_hits': arms[right]['non_diagnosis_hits']-arms[left]['non_diagnosis_hits'],
                             'more_hits_patients': sum(d > 0 for d in delta),
                             'equal_hits_patients': sum(d == 0 for d in delta),
                             'fewer_hits_patients': sum(d < 0 for d in delta)}
    combined = {'without_experience_mean_f1': (arms['A']['f1']+arms['C']['f1'])/2,
                'with_experience_mean_f1': (arms['B']['f1']+arms['D']['f1'])/2,
                'average_paired_f1_gain': sum(r['average_paired_f1_gain'] for r in selected)/30,
                'positive_gain_patients': sum(round(r['average_paired_f1_gain'],12) > 0 for r in selected),
                'zero_gain_patients': sum(round(r['average_paired_f1_gain'],12) == 0 for r in selected),
                'negative_gain_patients': sum(round(r['average_paired_f1_gain'],12) < 0 for r in selected),
                'net_more_hits_patients': sum(r['average_paired_tp_gain'] > 0 for r in selected),
                'positive_gain_without_extra_hits_patients': [r['study_id'] for r in selected
                    if r['average_paired_f1_gain'] > 1e-12 and r['average_paired_tp_gain'] == 0],
                'without_experience_event_arm_hits': arms['A']['tp']+arms['C']['tp'],
                'with_experience_event_arm_hits': arms['B']['tp']+arms['D']['tp']}
    assert abs(combined['with_experience_mean_f1']-combined['without_experience_mean_f1']
               -combined['average_paired_f1_gain']) < 1e-12
    limitations = [v.replace('同一20例', '同一30例') for v in evaluation20['limitations']]
    result = {'status': evaluation20['status'], 'patients': 30, 'answers': 120,
              'selected_ids': ids, 'new_vs_top20': ids[20:],
              'gold_events': sum(len(packets[s]['gold']) for s in ids),
              'gold_diagnoses': sum(g['category'] == 'diagnosis' for s in ids for g in packets[s]['gold']),
              'arm_summary': arms, 'comparisons': comparisons, 'combined_descriptive': combined,
              'selected_ranking': selected, 'rows': rows, 'limitations': limitations}
    R.write(OUT/'evaluation.json', result)
    R.write(OUT/'selection.json', {**selection20, 'selected_ids': ids,
                                  'extension_of': str(TOP20/'selection.json'), 'limitations': limitations})
    R.write(OUT/'event_changes.json', details)
    pct = lambda x: f'{x*100:.2f}%'
    pp = lambda x: f'{x*100:+.2f}'
    lines = ['# 效果前30例：探索性展示（2026-10-13）', '',
             '原20例名单、评分、报告均原样保存。本次从相同50例、相同v3评分和相同排序中扩展为前30例，未重新调用回答或评分模型。', '',
             '**两种prompt平均事件F1：无经验 '+pct(combined['without_experience_mean_f1'])+
             ' → 有经验 '+pct(combined['with_experience_mean_f1'])+'，提升 '+pp(combined['average_paired_f1_gain'])+' 个百分点。**', '',
             '选取依据仍是每位患者 ((B−A)+(D−C))/2；并列按平均净多命中数、病例编号排序。四组使用同一30例，不排除生成失败和已知问题病例。', '',
             f'平均F1上升{combined["positive_gain_patients"]}例、持平{combined["zero_gain_patients"]}例、下降{combined["negative_gain_patients"]}例；其中{combined["net_more_hits_patients"]}例两种prompt合计多命中，4例分数上升但净命中数未增加。新增的10例均平均持平。', '',
             '| prompt | 不加经验F1 | 加经验F1 | 改善（百分点） | 不加/加经验命中数 |',
             '|---|---:|---:|---:|---:|']
    for name, l, r in [('当前','A','B'),('改进','C','D')]:
        lines.append(f'| {name} | {pct(arms[l]["f1"])} | {pct(arms[r]["f1"])} | {pp(arms[r]["f1"]-arms[l]["f1"])} | {arms[l]["tp"]}/{arms[r]["tp"]} |')
    lines += ['', '| 组别 | 全预测口径F1 | 诊断类命中* | 非诊断命中 | 无法核验 | 生成失败 |',
              '|---|---:|---:|---:|---:|---:|']
    for a in ARMS:
        r = arms[a]
        lines.append(f'| {a} | {pct(r["f1_all_predictions_sensitivity"])} | {r["diagnosis_category_hits"]} | {r["non_diagnosis_hits"]} | {r["unobserved"]} | {r["generation_failed"]} |')
    lines += ['', f'共有{result["gold_events"]}条真实事件，其中诊断类{result["gold_diagnoses"]}条。主指标为患者等权F1，未知项排除预测分母；失败回答保留为0。', '',
              '*沿用v3诊断类匹配标签，含“将明确病原”等泛化预测；不等于预测对具体病原或最终确诊。现有漏标、来源污染和语义匹配问题尚未全部解决。', '',
              '| 子集 | 无经验平均F1 | 有经验平均F1 | 平均改善（百分点） |',
              '|---|---:|---:|---:|']
    for label, a, b in [('前20例', evaluation20['combined_descriptive']['without_experience_mean_f1'], evaluation20['combined_descriptive']['with_experience_mean_f1']),
                        ('前30例',combined['without_experience_mean_f1'],combined['with_experience_mean_f1']),
                        ('全部50例',(saved['arm_summary']['A']['f1']+saved['arm_summary']['C']['f1'])/2,(saved['arm_summary']['B']['f1']+saved['arm_summary']['D']['f1'])/2)]:
        lines.append(f'| {label} | {pct(a)} | {pct(b)} | {pp(b-a)} |')
    lines += ['', '这些子集都按结果事后挑选，只能展示哪些患者获益，不能证明经验对总体有效。扩大到30例仍是同一批50例的子集，不是新增30例独立实验；不计算子集显著性或置信区间。', '',
              '| 排名 | 病例 | 平均改善（百分点） | 当前prompt改善 | 改进prompt改善 | 当前/改进净多命中 | 标记 |',
              '|---:|---|---:|---:|---:|---:|---|']
    for r in selected:
        flag = '；'.join(r['flags']) or '本轮未列明问题'
        if r['rank'] > 20:
            flag = '新增；'+flag
        lines.append(f'| {r["rank"]} | {r["study_id"]} | {pp(r["average_paired_f1_gain"])} | {pp(r["B-A_f1"])} | {pp(r["D-C_f1"])} | {r["B-A_tp"]:+d}/{r["D-C_tp"]:+d} | {flag} |')
    lines += ['', '## 保存与复核', '',
              '本次确认v3所有文件与此前20例复核时的指纹一致，沿用此前50例200份回答的数值与结构复核；另核对30例120份回答的F1、排序和汇总。语义问题仍未关闭。', '',
              f'- [原20例报告（原样保留）]({OLD_REPORT})',
              f'- [30例评分与汇总]({OUT/"evaluation.json"})',
              f'- [30例名单与全50例排序]({OUT/"selection.json"})',
              f'- [30例新增与丢失命中事件]({OUT/"event_changes.json"})',
              f'- [保存指纹与复核记录]({OUT/"validation.json"})', '',
              '复现：`.venv/bin/python scripts/select_trajectory50_top30.py`。只写30例目录和本报告。', '']
    REPORT.write_text('\n'.join(lines))
    assert snapshot(V3) == current
    assert {**snapshot(TOP20), str(OLD_REPORT): R.sha(OLD_REPORT)} == preserved
    R.write(OUT/'validation.json', {'status': 'NUMERICAL_CHECKS_PASS_SEMANTIC_ISSUES_OPEN',
                                    'semantic_acceptance': False, 'top20_preserved_sha256': preserved,
                                    'reused_validation': str(TOP20/'validation.json'),
                                    'v3_files_unchanged': len(current), 'subset_rows_checked': 120,
                                    'ranking_consistent': True, 'top20_prefix_preserved': True})
    print(json.dumps({'report': str(REPORT), 'combined': combined, 'arms': arms,
                      'comparisons': comparisons, 'new_vs_top20': ids[20:]}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
