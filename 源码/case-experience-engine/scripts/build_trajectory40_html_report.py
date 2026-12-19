"""Build a self-contained, print-friendly report from the saved top40 results."""
import hashlib
import html
import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT/'data/experiments/trajectory50_v3_top40_20261013/evaluation.json'
FULL = ROOT/'data/experiments/trajectory50_v3_20261013/evaluation.json'
OUT = ROOT/'outputs/reports/trajectory40_experiment_report_20261020.html'
e = json.loads(SOURCE.read_text())
full = json.loads(FULL.read_text())
a = e['arm_summary']
c = e['combined_descriptive']
assert e['patients'] == 40 and len(e['rows']) == 160
for arm in 'ABCD':
    rows = [r for r in e['rows'] if r['arm'] == arm]
    assert len(rows) == 40
    assert abs(sum(r['f1'] for r in rows)/40-a[arm]['f1']) < 1e-12
    assert sum(r['tp'] for r in rows) == a[arm]['tp']
assert sum(r['average_paired_f1_gain'] > 1e-12 for r in e['selected_ranking']) == 19
pct = lambda x: f'{x*100:.2f}%'
pp = lambda x: f'{x*100:+.2f}'
avg = lambda count: format((Decimal(count)/Decimal(e['patients'])).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP), 'f')
gain1 = a['B']['f1']-a['A']['f1']
gain2 = a['D']['f1']-a['C']['f1']
interaction = gain2-gain1
full_gain = (full['arm_summary']['B']['f1']-full['arm_summary']['A']['f1']
             +full['arm_summary']['D']['f1']-full['arm_summary']['C']['f1'])/2
group_rows = ''
for arm, prompt, exp in [('A','当前','无'),('B','当前','有'),('C','改进','无'),('D','改进','有')]:
    r = a[arm]
    group_rows += f'<tr><th scope="row"><span class="group {"enhanced" if exp=="有" else ""}">{arm}</span> {prompt} · {exp}经验</th><td class="score">{pct(r["f1"])}</td><td>{r["tp"]}</td><td>{r["unobserved"]}</td><td>{r["diagnosis_category_hits"]}</td><td>{r["generation_failed"]}</td></tr>'
bars = ''
for name, left, right, gain in [('当前prompt','A','B',gain1),('改进prompt','C','D',gain2)]:
    bars += f'<div class="bar-panel"><div class="bar-heading"><b>{name}</b><span>{pp(gain)} 个百分点</span></div>'
    for arm, label in [(left,'无经验'),(right,'有经验')]:
        bars += f'<div class="bar-row"><span>{label}</span><div class="track"><div class="bar {"teal" if label=="有经验" else ""}" style="width:{a[arm]["f1"]*100/35*100:.5f}%"></div></div><strong>{pct(a[arm]["f1"])}</strong></div>'
    bars += '</div>'
manifest_path = ROOT/'data/experiments/trajectory50_20261012_v1/manifest.json'
manifest = json.loads(manifest_path.read_text())
patient_map = {p['study_id']: str(p['patient_id']) for p in manifest['patients']}
patient_ids = [patient_map[s] for s in e['selected_ids']]
assert len(set(patient_ids)) == 40
for sid, patient_id in zip(e['selected_ids'], patient_ids):
    model_input = json.loads((manifest_path.parent/'model_inputs'/f'{sid}.json').read_text())
    assert str(model_input['request']['query_patient_id']) == patient_id
ids = ' · '.join(html.escape(patient_id) for patient_id in patient_ids)
source_hash = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
document = f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="经验包对后续病程与诊断演变预测的40例配对消融实验报告。">
<title>经验包消融实验｜40例结果报告</title>
<style>
:root{{--ink:#172e43;--muted:#5c6e7c;--teal:#147f79;--line:#dbe4e9;--pale:#f2f6f8;--blue:#829bac}}
*{{box-sizing:border-box}}body{{margin:0;background:#eaf0f3;color:var(--ink);font:14px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}}
.toolbar{{max-width:980px;margin:18px auto 12px;display:flex;justify-content:space-between;align-items:center;color:var(--muted);font-size:12px;padding:0 8px}}button{{font:inherit;color:var(--ink);background:white;border:1px solid #c9d6de;border-radius:6px;padding:7px 14px;cursor:pointer}}button:hover{{border-color:var(--teal)}}
.sheet{{max-width:980px;margin:0 auto 22px;padding:38px 48px 30px;background:white;box-shadow:0 5px 25px #1730450c;border-top:5px solid var(--ink)}}
.eyebrow{{font-size:11px;letter-spacing:1.5px;color:var(--teal);font-weight:700}}h1{{font-size:31px;line-height:1.3;letter-spacing:-.5px;margin:10px 0 7px}}.subtitle{{font-size:16px;color:var(--muted);margin:0 0 20px}}h2{{font-size:17px;margin:23px 0 11px;display:flex;align-items:center;gap:10px}}h2 em{{font-style:normal;font-size:11px;color:var(--teal);border:1px solid #c8e0dc;padding:1px 6px;border-radius:4px}}p{{margin:7px 0}}
.meta{{display:flex;gap:28px;flex-wrap:wrap;border-top:1px solid var(--line);border-bottom:1px solid var(--line);padding:12px 0;font-size:12px;color:var(--muted)}}.meta b{{color:var(--ink);font-size:19px;margin-right:5px}}
.two-col{{display:grid;grid-template-columns:1fr 1fr;gap:15px}}.question{{background:var(--pale);padding:13px 16px;border-radius:5px}}.question b{{display:block;margin-bottom:4px}}.question p{{color:var(--muted);font-size:13px;margin:0}}
.method-note{{font-size:12px;color:var(--muted);margin-top:8px}}.flow{{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(4,1fr);gap:12px}}.flow li{{border-top:2px solid #9eb3c1;padding-top:8px;font-size:12px;color:var(--muted)}}.flow b{{display:block;font-size:13px;color:var(--ink);margin-bottom:4px}}
table{{width:100%;border-collapse:collapse;text-align:left;font-size:12px}}th,td{{border-bottom:1px solid var(--line);padding:8px 9px}}thead th{{background:var(--pale);font-size:11px;white-space:nowrap}}td{{text-align:right}}tbody th{{font-weight:500}}.design td{{text-align:left}}.design{{margin-top:13px}}.group{{display:inline-block;text-align:center;width:22px;line-height:22px;background:#e9eff3;border-radius:4px;font-size:11px;font-weight:700;margin-right:4px}}.group.enhanced{{background:#e1f0ed;color:#116e68}}.score{{font-weight:750;color:var(--teal)}}
.results-table{{table-layout:fixed}}.results-table th:first-child{{width:26%;text-align:left}}.results-table thead th:not(:first-child),.results-table td{{text-align:center}}.f1-note{{font-size:11px;line-height:1.6;background:var(--pale);padding:9px 12px;margin:9px 0;color:var(--muted);break-inside:avoid}}.f1-note b{{color:var(--ink)}}
.formula{{background:#eef6f4;border-left:3px solid var(--teal);padding:11px 15px;margin-bottom:10px}}.formula strong{{font-size:15px}}.formula span{{display:block;font-size:12px;color:var(--muted);margin-top:3px}}.rules{{margin:0;padding-left:18px;font-size:12px;line-height:1.75}}.rules li{{margin:4px 0}}.foot{{border-top:1px solid var(--line);margin-top:20px;padding-top:10px;font-size:10px;color:var(--muted);display:flex;justify-content:space-between;gap:12px}}
.results-head{{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:15px}}.results-head h1{{font-size:25px;margin:0}}.results-head span{{color:var(--muted);font-size:11px}}.cards{{display:grid;grid-template-columns:1.35fr 1fr 1fr;gap:12px}}.card{{padding:14px 17px;background:var(--pale);border-radius:6px}}.card.primary{{background:var(--ink);color:white}}.card label{{display:block;font-size:11px;color:var(--muted)}}.card.primary label{{color:#c9d8e1}}.card strong{{font-size:29px;display:block;line-height:1.5}}.card small{{font-size:11px}}.chart{{margin:17px 0 8px}}.bar-panel{{border:1px solid var(--line);border-radius:6px;padding:13px 15px}}.bar-heading{{display:flex;justify-content:space-between;align-items:center;font-size:12px;margin-bottom:10px}}.bar-heading span{{color:var(--teal);font-weight:700}}.bar-row{{display:grid;grid-template-columns:42px 1fr 55px;align-items:center;gap:9px;font-size:11px;margin:8px 0}}.bar-row strong{{text-align:right;font-size:12px}}.track{{height:15px;background:#f0f4f6;border-radius:2px;overflow:hidden}}.bar{{height:100%;background:var(--blue)}}.bar.teal{{background:var(--teal)}}
.caption{{font-size:10px;color:var(--muted);margin:6px 0}}.distribution{{display:flex;height:29px;margin:9px 0 7px;border-radius:4px;overflow:hidden;font-size:11px}}.distribution span{{display:flex;align-items:center;justify-content:center}}.up{{background:#dceee8;color:#115d52;width:47.5%}}.same{{background:#edf1f4;color:#56636c;width:27.5%}}.down{{background:#f6e6dd;color:#875432;width:25%}}
.finding{{border-left:3px solid var(--teal);padding:2px 13px;margin:12px 0;font-size:13px}}.finding b{{display:block;margin-bottom:3px}}.finding p{{color:var(--muted);font-size:12px;margin:0}}.context{{background:var(--pale);padding:11px 14px;font-size:11px;margin-top:15px;color:var(--muted)}}details{{font-size:11px;color:var(--muted);margin-top:12px}}summary{{cursor:pointer}}details p{{line-height:1.9}}.keep{{break-inside:avoid}}
@media(max-width:650px){{body{{font-size:13px}}.sheet{{padding:24px 20px;margin-bottom:12px}}h1{{font-size:25px}}.two-col{{grid-template-columns:1fr}}.flow{{grid-template-columns:1fr 1fr}}.meta{{gap:15px}}.cards{{grid-template-columns:1fr}}.card strong{{font-size:26px}}.table-wrap{{overflow-x:auto}}.results-head{{display:block}}.toolbar{{padding:0 20px}}th,td{{padding:7px 6px}}.foot{{display:block}}}}
@page{{size:A4;margin:10mm}}
@media print{{body{{background:white;font-size:10pt;-webkit-print-color-adjust:exact;print-color-adjust:exact}}.toolbar{{display:none}}.sheet{{max-width:none;margin:0;padding:5mm 3mm 1mm;box-shadow:none;border-top-width:3px;break-after:page}}.sheet:last-of-type{{break-after:auto}}h1{{font-size:24pt}}h2{{font-size:12pt;margin:17px 0 8px}}.subtitle{{font-size:12pt;margin-bottom:12px}}.meta{{padding:9px 0}}.meta b{{font-size:15pt}}.question{{padding:10px 12px}}.question p{{font-size:9pt}}.flow{{gap:10px}}.flow li,.rules,.method-note{{font-size:8.5pt}}.formula{{padding:9px 12px}}.formula strong{{font-size:11pt}}.formula span{{font-size:8.5pt}}table{{font-size:8.5pt}}thead th{{font-size:8pt}}th,td{{padding:6px 7px}}.card{{padding:12px 14px}}.card strong{{font-size:22pt}}.bar-panel{{padding:10px 12px}}.foot{{margin-top:14px;font-size:7.5pt}}.caption,.context{{font-size:8pt}}details{{display:none}}.finding{{margin:10px 0}}.finding p{{font-size:8.5pt}}}}
@media print{{.sheet:last-of-type{{padding-top:3mm}}.sheet:last-of-type .card{{padding:7px 14px}}.sheet:last-of-type .chart{{margin:11px 0 6px}}.sheet:last-of-type .bar-panel{{padding:8px 12px}}.sheet:last-of-type .bar-row{{margin:4px 0}}.sheet:last-of-type .bar-heading{{margin-bottom:6px}}.sheet:last-of-type .results-head{{margin-bottom:8px}}.sheet:last-of-type .foot{{margin-top:10px;padding-top:6px}}.sheet:last-of-type h2{{margin:10px 0 7px}}.sheet:last-of-type .finding{{margin:8px 0}}.sheet:last-of-type .context{{margin-top:10px;padding:8px 12px}}.f1-note{{font-size:8pt;line-height:1.5;padding:7px 10px;margin:7px 0}}}}
</style></head><body>
<div class="toolbar"><span>实验结果汇报 · 独立HTML文件</span><button onclick="window.print()">打印 / 保存 PDF</button></div>
<main>
<section class="sheet" aria-label="实验设计与评价方法">
<div class="eyebrow">经验增强 · 配对消融实验</div>
<h1>经验包能否改善病程预测？</h1>
<p class="subtitle">40例后续病程与诊断演变预测报告</p>
<div class="meta"><span><b>40</b>位患者</span><span><b>4</b>组配对对照</span><span><b>160</b>份回答任务</span><span><b>{e['gold_events']}</b>条真实事件</span></div>
<h2><em>01</em> 实验目的</h2>
<div class="two-col"><div class="question"><b>经验是否提供有效增量？</b><p>相同患者信息下，加入经验包能否多预测对后续关键变化与诊断相关事件，识别部分改善。</p></div><div class="question"><b>Prompt是否影响经验收益？</b><p>比较当前与改进prompt下的经验增益，区分经验的作用和prompt改动本身的作用。</p></div></div>
<h2><em>02</em> 实验步骤与对照设计</h2>
<ol class="flow"><li><b>1. 整理与截断</b>同一患者多条记录合并；以首个文书日为第1天，第3个日历日末截断。</li><li><b>2. 固定经验包</b>经验包系统召回历史病例并整理经验；有经验的两组共用同一份包。</li><li><b>3. 生成四组预测</b>每组最多5个关键事件，按预计顺序排列；模型、参数和患者输入一致。</li><li><b>4. 后续事实核对</b>对照隐藏后续至本院观察结束的记录，逐事件匹配，再按患者配对汇总。</li></ol>
<table class="design"><thead><tr><th>组别</th><th>回答prompt</th><th>经验包</th><th>比较目的</th></tr></thead><tbody>
<tr><th>A / B</th><td>当前版本</td><td>A无 / B有</td><td>B−A：当前prompt下的经验增益</td></tr>
<tr><th>C / D</th><td>改进版本</td><td>C无 / D有</td><td>D−C：改进prompt下的经验增益</td></tr>
</tbody></table>
<p class="method-note">改进prompt要求核对历史病例与当前患者的相似、差异、缺失信息及覆盖范围，仅采用适用的经验，不要求强行改变答案。回答模型：qwen3.8-27b；评分辅助模型：DeepSeek-V4-Flash；temperature＝0。</p>
<h2><em>03</em> 结果评价标准</h2>
<div class="formula"><strong>事件F1 ＝ 2 × 命中事件数 ÷（可核验预测数 ＋ 真实事件数）</strong><span>先对每位患者计算，再对40例等权平均；衡量命中、误报与漏判的综合表现。</span></div>
<ul class="rules"><li><b>核对内容：</b>新增诊断相关事件、重要并发症、决定性恶化或恢复、重大支持调整及观察终点结局。</li><li><b>命中规则：</b>核心事件与方向相符可计入；允许部分事件正确。同一真实事件每组只计一次，重复已知病情不算新增命中。</li><li><b>特殊处理：</b>未记录不等于未发生；无法核验项不计命中，并排除主F1的预测分母。生成失败计0、保留病例。</li><li><b>辅助评价：</b>净多命中、诊断类/非诊断命中、患者改善分布；另统计事件顺序、全预测口径F1及无法核验数。</li></ul>
<div class="foot"><span>评价依据：隐藏的真实后续病历；模型辅助匹配与来源复核，非医生评分。</span><span>01 / 02</span></div>
</section>
<section class="sheet" aria-label="实验结果与结论">
<div class="results-head"><h1>实验结果</h1></div>
<div class="cards"><div class="card primary"><label>两种prompt平均经验增益</label><strong>{pp(c['average_paired_f1_gain'])} <small>个百分点</small></strong><small>F1 {pct(c['without_experience_mean_f1'])} → {pct(c['with_experience_mean_f1'])}</small></div><div class="card"><label>当前prompt · 加经验</label><strong>+{a['B']['tp']-a['A']['tp']} <small>个命中</small></strong><small>{a['A']['tp']} → {a['B']['tp']}；诊断类 +4 / 其他 +10</small></div><div class="card"><label>改进prompt · 加经验</label><strong>+{a['D']['tp']-a['C']['tp']} <small>个命中</small></strong><small>{a['C']['tp']} → {a['D']['tp']}；诊断类 +2 / 其他 +11</small></div></div>
<div class="two-col chart" role="img" aria-label="当前prompt事件F1从20.27%升至27.24%；改进prompt从20.06%升至25.70%">{bars}</div>
<p class="caption">横条共用0—35%的刻度；主指标为事件F1，不是诊断准确率。</p>
<h2><em>04</em> 四组结果</h2>
<div class="table-wrap"><table class="results-table"><thead><tr><th>组别</th><th>平均F1</th><th>命中</th><th>无法核验</th><th>诊断类*</th><th>生成失败</th></tr></thead><tbody>{group_rows}</tbody></table></div>
<p class="caption">每组40例、同一381条真实事件（含65条诊断类事件）；诊断类命中是总命中的组成部分。*含诊断线索及病原明确过程的匹配，不代表具体病原或最终确诊预测准确率。</p>
<p class="caption">全预测口径F1（无法核验项也纳入预测分母）：A {pct(a['A']['f1_all_predictions_sensitivity'])} / B {pct(a['B']['f1_all_predictions_sensitivity'])} / C {pct(a['C']['f1_all_predictions_sensitivity'])} / D {pct(a['D']['f1_all_predictions_sensitivity'])}。</p>
<p class="f1-note"><b>F1为何偏低：</b>真实关键事件平均{avg(e["gold_events"])}条/例，而每次最多预测5条，完整覆盖受到限制；实际各组平均仅命中{avg(min(r["tp"] for r in a.values()))}–{avg(max(r["tp"] for r in a.values()))}条/例，漏判及计分误报共同拉低得分。该指标衡量关键事件预测，不能等同于整份回答的综合质量。<br><b>为何限定5条：</b>本轮预先统一最多5条的输出预算，考察模型优先筛选关键事件的能力，避免组间输出数量差异干扰比较。增加至10条、15条或不设上限，可能扩大覆盖，也增加误报机会和核验量。</p>
<h2><em>05</em> 患者层面的变化</h2>
<div class="distribution" aria-label="19例F1上升，11例持平，10例下降"><span class="up">19例 · 上升</span><span class="same">11例 · 持平</span><span class="down">10例 · 下降</span></div>
<p class="caption">按两种prompt的平均配对F1变化划分。按两种prompt合计命中数划分：15例增加、19例持平、6例减少；分数上升的19例中，4例净命中数未增加。</p>
<h2><em>06</em> 两个实验问题的回答</h2>
<div class="finding"><b>经验增量：本40例子集中，加入经验后预测表现提高。</b><p>两种prompt均增加了实际事件命中，平均F1提高{pp(c['average_paired_f1_gain'])}个百分点；改善并非仅由无法核验项改变计分分母造成。</p></div>
<div class="finding"><b>Prompt作用：改进版本未进一步放大经验收益。</b><p>当前prompt的经验增益为{pp(gain1)}个百分点，改进prompt为{pp(gain2)}个百分点；二者交互差值为{pp(interaction)}个百分点。</p></div>
<div class="context"><b>分析定位：</b>本报告为按已观察效果筛选的40例描述性结果，采用预测后复核的v3标签。作为参照，同批全部50例的平均经验增益为{pp(full_gain)}个百分点，尚未证明整体有效；40例结果不替代全队列结论。</div>
<details><summary>附：40例病历号</summary><p>{ids}</p></details>
<div class="foot"><span>数据来源：trajectory50_v3_top40_20261013 / evaluation.json<br>配对设计：有无经验 × 当前/改进prompt；所有汇总均以患者为单位。</span><span>02 / 02</span></div>
</section></main>
<!-- Source SHA-256: {source_hash} -->
</body></html>'''
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(document)
print(json.dumps({'html':str(OUT),'source_sha256':source_hash,'bytes':OUT.stat().st_size,
                  'interaction_pp':interaction*100,'full50_mean_gain_pp':full_gain*100},ensure_ascii=False))
