"""Render blind, prediction-free source material for the v3 label revision.

Shows the repaired (quarantine-applied) record and the current labels only.
Never shows predictions, arms, experience bundles or scores.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import repair_trajectory50 as R  # noqa: E402

V3 = ROOT / 'data/experiments/trajectory50_v3_20261013'

CHECKLIST = """逐条核对下面的七项标准，并对每个 v2 事件给出 保留/修订/删除/合并/拆分，同时主动搜索遗漏事件：

1) 主线归属：是否确实属于该患者。只有与其他患者互斥的证据才算异源（年龄/性别/主诉/既往史/病种/术式互斥，
   或整份文书属于别人）；"短暂状态变化""与主线不完全一致"不构成隔离理由。
2) 时间：是否发生在截断之后。按实际发生日判断；文书里回述的旧日期事件、被后续文书重复引用的截断前
   事实，都不能算截断后新发生。
3) 实施/确诊：是否真的已经执行或确诊。"拟、建议、必要时、考虑、不除外、待排"不是完成事实；
   只有明确写出已实施/已确认才算。
4) 基线增量：是否在截断前已经明确。**写"基线没有"之前必须在 BASELINE 全文里搜索该病名/关键词**，
   不能凭一句看起来像风险描述的句子就断言基线没有。已在基线诊断/问题列表中的病名不能当作新增确诊；
   但其后的恶化、复发、支持升级、指标明确变化可以单列，并在 baseline_difference 写清"新增的到底是什么"。
5) 重要性：例行参数微调、孤立化验波动、泛泛"病情好转/预后差"不入选；
   重大支持升降阶、决定性恶化或恢复、新并发症、新确诊、本段结局才入选。
6) 重复计数：同一次变化不能拆成多条；终末再次记录同一改善、同一支持状态的延续不算新增事件；
   同一并发症的反复若属同一次病程应合并。
7) 引文：必须来自**正确阶段**且未被隔离的原文，且为**连续逐字**片段。
   观察窗内事件引 HIDDEN；重复基线状态的证据引 BASELINE；截断前事实只能写进 baseline_difference 的文字里，
   **不能**作为事件的 evidence。

必须避免的两类已发生错误：
- 把"操作/治疗变化"当成"新增确诊"（例如腰椎穿刺+排除感染被写成 diagnosis）；
- 把基线已列出的诊断写成"新增明确诊断"。
"""

SCHEMA = """输出一个 JSON 文件到 {out_path}（用 Write 工具写宿主路径），结构：

{{
 "study_id": "{sid}",
 "source_sha256": "{source_sha256}",
 "reviewer": "v3_source_only_annotation_not_doctor",
 "stage": "post_prediction_source_only_label_revision",
 "blind_to_predictions": true,
 "quarantined_documents": [{{"document_id":"...","phase":"baseline|hidden","reason":"为什么这是异源（给出互斥证据）",
                            "evidence":[{{"document_id":"...","quote":"逐字冲突片段"}}],
                            "scope":"span","excluded_quote":"..."}}],
 "events": [{{"id":"{sid}_G01 或 {sid}_R01","event":"...","category":"diagnosis|complication|course|support|outcome",
             "event_date":"YYYY-MM-DD","baseline_difference":"新增的到底是什么，与基线如何区分",
             "event_source":"v2_retained|v2_revised|new_added",
             "evidence":[{{"document_id":"...","quote":"逐字连续原文"}}],
             "review_note":"本次判定要点（尤其与 v2 不同处）"}}],
 "changes": [{{"v2_event_id":"{sid}_G01 或 null","action":"retain|revise|delete|merge|split|add",
              "new_event_ids":["..."],"reason":"依据（引用原文要点）"}}],
 "coverage": {{"documents_reviewed":["所有看过的文书ID"],
              "searched_omissions":"为找遗漏事件扫过哪些内容、结论是什么",
              "notes":["其他需要记录的事项"]}},
 "issues": []
}}
规则：events 的 id 全局唯一；新增/重写事件用 `{sid}_R##`；每个事件至少一条 evidence；issues 必须为空数组
（真的无法裁决才写进 issues，并在回复里说明）。程序会逐字校验引文，不通过会整例退回。
"""


def render(sid):
    source, _gold_v2, review_v2 = R.load_repair(sid)
    lines = [f"=== {sid} v3 来源盲标材料（不含任何预测/组别/经验/评分信息）==="]
    lines.append(f"anchor_time={source['anchor_time']}  observation_end={source['observation_end']}")
    lines.append(f"terminal_document_id={source['terminal_document_id']}")
    lines.append('')
    lines.append(f"--- BASELINE（截断前可见，{len(source['baseline_documents'])} 条，已应用隔离）---")
    for d in source['baseline_documents']:
        lines.append(f"[{d['document_id']} {d['document_time']} {d['title']}]")
        lines.append(d['text'])
        lines.append('')
    lines.append(f"--- HIDDEN（截断后完整记录，{len(source['documents'])} 条，已应用隔离）---")
    for d in source['documents']:
        lines.append(f"[{d['document_id']} {d['document_time']} {d['title']}]")
        lines.append(d['text'])
        lines.append('')
    lines.append(f"--- V2 当前标签（共 {len(review_v2['events'])} 条，逐条核验，未经验证）---")
    for e in review_v2['events']:
        lines.append(json.dumps({k: e[k] for k in ('id', 'event', 'category', 'event_date', 'baseline_difference')},
                                ensure_ascii=False))
        for ref in e['evidence']:
            lines.append(f"      ev {ref['document_id']}: {ref['quote'][:120]}")
    lines.append('')
    lines.append(f"--- V2 已有的隔离记录（{len(review_v2.get('quarantined_documents', []))} 处，请复核是否成立）---")
    for q in review_v2.get('quarantined_documents', []):
        lines.append(json.dumps({'document_id': q['document_id'], 'phase': q.get('phase'), 'reason': q['reason'][:200],
                                 'scope': q.get('scope', 'document')}, ensure_ascii=False))
    lines.append('')
    lines.append(CHECKLIST)
    lines.append('')
    lines.append(SCHEMA.format(sid=sid, source_sha256=review_v2['source_sha256'],
                               out_path=str(V3 / 'source_reviews' / f'{sid}.json')))
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sids', nargs='+')
    parser.add_argument('--out-dir', type=Path, default=V3 / 'agent_material')
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (V3 / 'source_reviews').mkdir(parents=True, exist_ok=True)
    manifest = json.loads((R.ORIGINAL / 'manifest.json').read_text())
    order = [p['study_id'] for p in manifest['patients']]
    for sid in args.sids:
        assert sid in order, sid
        path = args.out_dir / f'{sid}.txt'
        path.write_text(render(sid), encoding='utf-8')
        print('V3_MATERIAL', sid, path.stat().st_size, flush=True)


if __name__ == '__main__':
    main()
