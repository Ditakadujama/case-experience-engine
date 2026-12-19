"""Use the saved ranking for top40; preserve top20, top30 and all v3 inputs."""
import json

import repair_trajectory50 as R
from select_trajectory50_top20 import ARMS, ROOT, V3, snapshot, summarize

OUT = ROOT/'data/experiments/trajectory50_v3_top40_20261013'
REPORT = ROOT/'docs/experiments/trajectory50_top40_20261013.md'


def prior_snapshot():
    fingerprints = {}
    for n in (20, 30):
        fingerprints.update(snapshot(ROOT/f'data/experiments/trajectory50_v3_top{n}_20261013'))
        p = ROOT/f'docs/experiments/trajectory50_top{n}_20261013.md'
        fingerprints[str(p)] = R.sha(p)
    return fingerprints


def main():
    preserved = prior_snapshot()
    previous = {n: R.read(ROOT/f'data/experiments/trajectory50_v3_top{n}_20261013/evaluation.json')
                for n in (20, 30)}
    base = ROOT/'data/experiments/trajectory50_v3_top20_20261013'
    selection = R.read(base/'selection.json')
    receipt = R.read(base/'validation.json')
    inputs = snapshot(V3)
    assert inputs == receipt['input_sha256'], 'v3 changed since the numerical audit'
    assert R.sha(V3/'evaluation.json') == selection['input_sha256']
    ranking = selection['all50_ranking']
    assert len(ranking) == 50 and len({r['study_id'] for r in ranking}) == 50
    assert ranking == sorted(ranking, key=lambda r: (-round(r['average_paired_f1_gain'],12),
                                                    -r['average_paired_tp_gain'], r['study_id']))
    selected = ranking[:40]
    ids = [r['study_id'] for r in selected]
    for n in (20, 30):
        assert ids[:n] == previous[n]['selected_ids']
    saved = R.read(V3/'evaluation.json')
    bp = {}
    for r in saved['rows']:
        assert r['arm'] not in bp.setdefault(r['study_id'], {})
        bp[r['study_id']][r['arm']] = r
    for r in ranking:
        p = bp[r['study_id']]
        for a in ARMS:
            assert abs(p[a]['f1']-2*p[a]['tp']/(p[a]['verifiable']+p[a]['gold_events'])) < 1e-12
        assert abs(r['average_paired_f1_gain']-(p['B']['f1']-p['A']['f1']+p['D']['f1']-p['C']['f1'])/2) < 1e-12
    rows = [bp[s][a] for s in ids for a in ARMS]
    arms = summarize(rows)
    packets = {s: R.read(V3/'regrade_packets'/f'{s}.json') for s in ids}
    comparisons, details = {}, []
    for name, left, right in [('B-A','A','B'), ('D-C','C','D')]:
        deltas, gained, lost = [], 0, 0
        for sid in ids:
            l, r = bp[sid][left], bp[sid][right]
            lh, rh = set(l['matched'].values()), set(r['matched'].values())
            book = {g['id']: g for g in packets[sid]['gold']}
            deltas.append(r['tp']-l['tp'])
            gained += len(rh-lh); lost += len(lh-rh)
            details.append({'study_id': sid, 'comparison': name,
                            'gained': [book[g] for g in sorted(rh-lh)],
                            'lost': [book[g] for g in sorted(lh-rh)]})
        assert gained-lost == sum(deltas)
        comparisons[name] = {'f1_gain': arms[right]['f1']-arms[left]['f1'], 'net_hits': sum(deltas),
                             'diagnosis_category_net_hits': arms[right]['diagnosis_category_hits']-arms[left]['diagnosis_category_hits'],
                             'non_diagnosis_net_hits': arms[right]['non_diagnosis_hits']-arms[left]['non_diagnosis_hits'],
                             'gained_event_arm_pairs': gained, 'lost_event_arm_pairs': lost,
                             'more_hits_patients': sum(d > 0 for d in deltas),
                             'equal_hits_patients': sum(d == 0 for d in deltas),
                             'fewer_hits_patients': sum(d < 0 for d in deltas)}
    combined = {'without_experience_mean_f1': (arms['A']['f1']+arms['C']['f1'])/2,
                'with_experience_mean_f1': (arms['B']['f1']+arms['D']['f1'])/2,
                'average_paired_f1_gain': sum(r['average_paired_f1_gain'] for r in selected)/40,
                'positive_gain_patients': sum(round(r['average_paired_f1_gain'],12) > 0 for r in selected),
                'zero_gain_patients': sum(round(r['average_paired_f1_gain'],12) == 0 for r in selected),
                'negative_gain_patients': sum(round(r['average_paired_f1_gain'],12) < 0 for r in selected),
                'net_more_hits_patients': sum(r['average_paired_tp_gain'] > 0 for r in selected),
                'net_equal_hits_patients': sum(r['average_paired_tp_gain'] == 0 for r in selected),
                'net_fewer_hits_patients': sum(r['average_paired_tp_gain'] < 0 for r in selected),
                'without_experience_event_arm_hits': arms['A']['tp']+arms['C']['tp'],
                'with_experience_event_arm_hits': arms['B']['tp']+arms['D']['tp']}
    assert abs(combined['with_experience_mean_f1']-combined['without_experience_mean_f1']
               -combined['average_paired_f1_gain']) < 1e-12
    limitations = [v.replace('同一20例', '同一40例') for v in previous[20]['limitations']]
    result = {'status': previous[20]['status'], 'patients': 40, 'answers': 160,
              'selected_ids': ids, 'new_vs_top30': ids[30:], 'selected_ranking': selected,
              'gold_events': sum(len(p['gold']) for p in packets.values()),
              'gold_diagnoses': sum(g['category'] == 'diagnosis' for p in packets.values() for g in p['gold']),
              'arm_summary': arms, 'comparisons': comparisons, 'combined_descriptive': combined,
              'rows': rows, 'limitations': limitations}
    R.write(OUT/'evaluation.json', result)
    R.write(OUT/'selection.json', {**selection, 'selected_ids': ids, 'limitations': limitations})
    R.write(OUT/'event_changes.json', details)
    pct = lambda x: f'{100*x:.2f}%'
    pp = lambda x: f'{100*x:+.2f}'
    lines = ['# 效果前40例：探索性展示（2026-10-13）', '',
             '原20例和30例报告、名单、评分均保留。本次复用同一批50例的回答和评分，从冻结的排序取前40例，没有新调用模型。', '',
             '**两种prompt平均F1：无经验 '+pct(combined['without_experience_mean_f1'])+' → 有经验 '+pct(combined['with_experience_mean_f1'])+
             '，改善 '+pp(combined['average_paired_f1_gain'])+' 个百分点。**', '',
             f'平均F1提升{combined["positive_gain_patients"]}例、持平{combined["zero_gain_patients"]}例、下降{combined["negative_gain_patients"]}例。两种prompt合计命中数增加{combined["net_more_hits_patients"]}例、持平{combined["net_equal_hits_patients"]}例、减少{combined["net_fewer_hits_patients"]}例。', '',
             '选择依据仍为每位患者 ((B−A)+(D−C))/2；并列按平均净多命中数、编号排序；四组使用同一40例。', '',
             '| prompt | 不加经验F1 | 加经验F1 | 改善（百分点） | 不加/加经验命中数 |',
             '|---|---:|---:|---:|---:|']
    for label, left, right in [('当前','A','B'), ('改进','C','D')]:
        lines.append(f'| {label} | {pct(arms[left]["f1"])} | {pct(arms[right]["f1"])} | {pp(arms[right]["f1"]-arms[left]["f1"])} | {arms[left]["tp"]}/{arms[right]["tp"]} |')
    lines += ['', '| 组别 | 全预测口径F1 | 诊断类命中* | 非诊断命中 | 无法核验 | 生成失败 |',
              '|---|---:|---:|---:|---:|---:|']
    for a in ARMS:
        r = arms[a]
        lines.append(f'| {a} | {pct(r["f1_all_predictions_sensitivity"])} | {r["diagnosis_category_hits"]} | {r["non_diagnosis_hits"]} | {r["unobserved"]} | {r["generation_failed"]} |')
    lines += ['', f'40例共{result["gold_events"]}条真实事件，其中诊断类{result["gold_diagnoses"]}条。F1按患者等权平均，未知项排除主计分预测分母，生成失败保留为0。', '',
              '*诊断类命中沿用v3标签，含泛化“将明确病原”的匹配，不等于预测对具体病原或最终确诊。', '',
              '| 子集 | 无经验平均F1 | 有经验平均F1 | 改善（百分点） |',
              '|---|---:|---:|---:|']
    for n in (20, 30):
        c = previous[n]['combined_descriptive']
        lines.append(f'| 前{n}例 | {pct(c["without_experience_mean_f1"])} | {pct(c["with_experience_mean_f1"])} | {pp(c["average_paired_f1_gain"])} |')
    lines.append(f'| 前40例 | {pct(combined["without_experience_mean_f1"])} | {pct(combined["with_experience_mean_f1"])} | {pp(combined["average_paired_f1_gain"])} |')
    full_no = (saved['arm_summary']['A']['f1']+saved['arm_summary']['C']['f1'])/2
    full_yes = (saved['arm_summary']['B']['f1']+saved['arm_summary']['D']['f1'])/2
    lines += [f'| 全50例 | {pct(full_no)} | {pct(full_yes)} | {pp(full_yes-full_no)} |', '',
              '这是事后按效果筛选的展示，扩大为40例仍非独立验证。标签漏标、来源污染、诊断匹配范围问题仍在，不计算子集显著性或将其替代全50例结论。', '',
              '| 排名 | 病例 | 平均改善（百分点） | 当前prompt改善 | 改进prompt改善 | 当前/改进净多命中 | 标记 |',
              '|---:|---|---:|---:|---:|---:|---|']
    for r in selected:
        flag = '；'.join(r['flags']) or '本轮未列明问题'
        if r['rank'] > 30:
            flag = '新增；'+flag
        lines.append(f'| {r["rank"]} | {r["study_id"]} | {pp(r["average_paired_f1_gain"])} | {pp(r["B-A_f1"])} | {pp(r["D-C_f1"])} | {r["B-A_tp"]:+d}/{r["D-C_tp"]:+d} | {flag} |')
    lines += ['', '## 保存与复核', '',
              'v3输入与20例复核指纹一致，沿用此前50例200份回答数值和结构复核；本次重算各患者F1、冻结排序和40例汇总。保存指纹确认20例和30例产物均未变化。语义问题尚未关闭。', '',
              f'- [40例汇总与评分]({OUT/"evaluation.json"})',
              f'- [40例名单与全50例排序]({OUT/"selection.json"})',
              f'- [逐例新增与丢失命中事件]({OUT/"event_changes.json"})',
              f'- [保存指纹及复核记录]({OUT/"validation.json"})', '',
              '复现：`.venv/bin/python scripts/select_trajectory50_top40.py`。只写40例目录和报告。', '']
    REPORT.write_text('\n'.join(lines))
    assert snapshot(V3) == inputs and prior_snapshot() == preserved
    R.write(OUT/'validation.json', {'status': 'NUMERICAL_CHECKS_PASS_SEMANTIC_ISSUES_OPEN',
                                    'semantic_acceptance': False, 'prior_outputs_preserved_sha256': preserved,
                                    'reused_validation': str(base/'validation.json'),
                                    'v3_files_unchanged': len(inputs), 'subset_rows': 160,
                                    'top20_and_top30_prefix_preserved': True})
    print(json.dumps({'report': str(REPORT), 'combined': combined, 'arms': arms,
                      'comparisons': comparisons, 'new_vs_top30': ids[30:]}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
