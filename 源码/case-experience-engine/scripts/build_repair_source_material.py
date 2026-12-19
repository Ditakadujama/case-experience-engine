"""Render source-only repair packets into reviewable material for label repair.

Read-only over the frozen originals; writes text dumps only.
"""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPAIR = ROOT / 'data/experiments/trajectory50_repaired_20261013_v2'

INSTRUCTIONS = """任务：重做该患者的"截断后真实关键事件"标签（source-only，不得参考任何模型预测或组别）。

背景：这是对已冻结标签的预测后修复。上一版标签存在三类错误：把"计划/需求"当成已执行事实、把
截断前已有的诊断当成新增确诊、把与其他患者混入的异主线模板文字当成该患者的病程。本轮要把真实
发生的关键事件重新核实一遍。

规则：
1. 只读本文件的 BASELINE（截断前可见）与 HIDDEN（截断后完整记录）。不要引用任何预测内容。
2. 事件必须发生在 (anchor_time 的日期, observation_end 的日期] 之间；文档里回述的旧日期不算。
3. 关键事件=新确诊/新明确病原；重要并发症或复发；决定性恶化或恢复转折；重大脏器支持升降阶
   （呼吸支持升级降级、撤机尝试与失败、血管活性药/抗凝启用停用、输血、CRRT 等）；本段观测结束
   时的结局。例行操作、孤立化验波动、泛泛风险提示不单列。
4. "拟/建议/考虑/必要时/可能"是计划或推测，不能写成已执行或已确诊；只有正文明确写出已实施或已确认
   才算。既有状态持续不算新增，除非出现明确的升级/恶化/复发。
5. 每个事件必须给至少一条 evidence：同一 document_id 的**逐字连续原文片段**（直接从本文件复制，
   不要拼接不同句子，不要改写）。日期用 YYYY-MM-DD；引用"昨日"等相对时间要换算成实际发生日。
6. 旧标签（GOLD_V1）逐条复查：保留(retain)/修订(revise)/删除(delete)，并补齐遗漏(add)。
   新增或修订后的事件用 `{sid}_R##` 编号（G01 等旧编号如无改动可保留）。
7. 如果发现某文书或某段落明显不属于该患者主线（例如年龄/主诉/既往史/病种与主线冲突，或一串
   与其他患者重复的模板文字），把它列入 quarantined_documents，reason 写明依据，evidence 给出
   该文书内的逐字冲突片段；范围只在某段落时用 "scope":"span" 并给 "excluded_quote"。
   不要因为难读就隔离；必须有明确冲突证据。
8. 如果确实无法判定某个问题（例如完成事实无法确认），写进 issues 数组（issues 非空会让整例作废，
   只在真的无法裁决时使用）。

输出：写一个 JSON 文件到 {out_path}，结构如下（不要写别的内容）：
{{
 "study_id": "{sid}",
 "source_sha256": "{source_sha256}",
 "reviewer": "source_only_repair_not_doctor",
 "stage": "post_prediction_source_only_label_repair_before_regrading",
 "quarantined_documents": [{{"document_id":"...","phase":"baseline|hidden","reason":"...","evidence":[{{"document_id":"...","quote":"..."}}],
                            "scope":"span","excluded_quote":"..."}}],
 "events": [{{"id":"{sid}_G01","event":"...","category":"diagnosis|complication|course|support|outcome",
             "event_date":"YYYY-MM-DD","baseline_difference":"为什么这是截断后新增",
             "evidence":[{{"document_id":"...","quote":"逐字连续原文"}}]}}],
 "changes": [{{"old_event_id":"{sid}_G01 或 null","action":"retain|revise|delete|add","new_event_ids":["..."],"reason":"..."}}],
 "coverage": {{"documents_reviewed":["所有看过的文书ID"],"notes":"..."}},
 "issues": []
}}
每条 evidence 的 quote 必须在对应文书原文中逐字存在；程序会核验，不通过会整例退回。
"""


def render(sid):
    packet = json.loads((REPAIR / 'source_only_packets' / f'{sid}.json').read_text())
    source = packet['source']
    lines = [f"=== {sid} 截断后关键事件标签复核材料 ==="]
    lines.append(f"anchor_time={packet['anchor_time']}  observation_end={packet['observation_end']}")
    lines.append(f"terminal_document_id={packet['terminal_document_id']}")
    lines.append(f"compression={packet['compression']}")
    lines.append(f"source_sha256={packet['source_sha256']}")
    lines.append('')
    lines.append(f"--- BASELINE（截断前可见，{len(source['baseline_documents'])} 条）---")
    for d in source['baseline_documents']:
        lines.append(f"[{d['document_id']} {d['document_time']} {d['title']}]")
        lines.append(d['text'])
        lines.append('')
    lines.append(f"--- HIDDEN（截断后完整记录，{len(source['documents'])} 条）---")
    for d in source['documents']:
        lines.append(f"[{d['document_id']} {d['document_time']} {d['title']}]")
        lines.append(d['text'])
        lines.append('')
    lines.append(f"--- GOLD_V1（上一版冻结标签，共 {len(packet['gold_v1'])} 条，逐条复查）---")
    for g in packet['gold_v1']:
        lines.append(json.dumps(g, ensure_ascii=False))
    lines.append('')
    lines.append(INSTRUCTIONS.format(sid=sid, source_sha256=packet['source_sha256'],
                                     out_path=str(REPAIR / 'source_reviews' / f'{sid}.json')))
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sids', nargs='+')
    parser.add_argument('--out-dir', type=Path, default=REPAIR / 'agent_material2')
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for sid in args.sids:
        path = args.out_dir / f'{sid}.txt'
        path.write_text(render(sid), encoding='utf-8')
        print('MATERIAL', sid, path.stat().st_size, flush=True)


if __name__ == '__main__':
    main()
