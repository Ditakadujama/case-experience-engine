"""Cited historical follow-up excerpts for the opt-in broad recall method.

Availability is not evidence of predictive value or confirmed comparability.
The strict planner/applicability/aggregation path is deliberately untouched.
"""
from .models import Bundle, BuildResponse, EvidenceSlice, Claim, Pattern
from .temporal import BoundaryError, split, snapshot_hash, event_payload, comparison_time
from .summary_source import LIMITATIONS
from .event_selection import is_critical, HARD_EVENT

TOPIC = '历史病程观察（可比性未确认）'
LIMITS = [
    '宽松召回仅按已知状态词项选择历史阶段，不要求轨迹对齐、最低相似度或至少三位患者。',
    '临床可比性未确认，相关性可能很弱；下列内容只表示历史记录，不证明当前患者会出现相同变化。',
    '未经过模型聚合；有可引用的历史片段不等于已证明存在增量价值，不推断疗效、因果或概率。',
]


def excerpt(event, anchor):
    value = event_payload(event, anchor)
    # Keep whole bounded source events: a late severe finding must not be cut.
    value['source_refs'] = [r.model_dump(mode='json')
                            for r in event.source_refs]
    value['text'] = value['source_refs'][0]['quote']
    value['excerpt_truncated'] = False
    return value


def validate(bundle, excluded):
    units = {u['id']: u for u in bundle.case_evidence_units}
    if len(units) != len(bundle.case_evidence_units): raise BoundaryError('宽松证据 ID 重复')
    used = set()
    for pattern in bundle.trajectory_branches:
        if not set(pattern.evidence_refs) <= units.keys(): raise BoundaryError('宽松模式引用不存在')
        bound = {units[k]['case_id'] for k in pattern.evidence_refs}
        if bound != set(pattern.case_ids): raise BoundaryError('宽松病例与证据未绑定')
        if len(pattern.evidence_refs)!=1 or not pattern.text.endswith(units[pattern.evidence_refs[0]]['text']):
            raise BoundaryError('宽松模式文本未绑定后续原文')
        used.update(bound)
    for unit in units.values():
        if unit['case_id'] in excluded: raise BoundaryError('宽松模式引用了排除患者')
        events = {e['event_id']: e for e in unit['events']}
        if not unit['event_refs'] or not set(unit['event_refs']) <= events.keys():
            raise BoundaryError('宽松事件引用未绑定')
        cited = [events[k] for k in unit['event_refs']]
        if not any(e['relative_hours'] > 0 for e in cited): raise BoundaryError('宽松经验缺少后续事件')
        if not any(e['relative_hours'] <= 0 for e in cited): raise BoundaryError('宽松经验缺少比较前状态')
        sources = {r['source_id']: r for e in cited for r in e['source_refs']}
        if not unit['source_refs'] or not set(unit['source_refs']) <= sources.keys():
            raise BoundaryError('宽松来源引用未绑定')
        if any(not set(unit['source_refs']) & {r['source_id'] for r in e['source_refs']} for e in cited):
            raise BoundaryError('宽松事件缺少对应来源')
        if not any(unit['text'] in r['quote'] for e in cited if e['relative_hours'] > 0 for r in e['source_refs']):
            raise BoundaryError('宽松历史观察不是后续原文')
        if any(e['relative_hours'] > 72 for e in cited): raise BoundaryError('宽松经验超出72小时观察窗')
    if bundle.case_useful and not used: raise BoundaryError('宽松经验至少需要一位实际引用患者')
    return used


async def build(engine, req, trace, *, build_timeout=None):
    if engine.s.mode != 'live' or not engine.retrospective or engine.retriever is None:
        raise BoundaryError('宽松召回仅支持循迹的真实 ICU 摘要来源')
    from .engine import units_from, validate_slice
    trace.diagnostics = {'recall_mode': 'broad', 'score_kind': 'lexical_state_overlap',
                         'min_score': None, 'minimum_cited_history_patients': 1,
                         'comparability': 'UNCONFIRMED', 'model_aggregation': False,
                         'case_useful_meaning': 'cited_history_available; predictive_increment_not_established'}
    async with engine.recall_stage(trace,build_timeout):
        candidates = await engine.retriever.search(req, None, trace)
        trace.save('02_top20_cases', candidates)
    selected = []; units = []; patterns = []; rejected = []; timelines = []; coverage_audit = {}; coverage_warnings = []
    excluded = set(req.excluded_patient_ids) | {req.query_patient_id}; seen = set()
    async with trace.stage('broad_source_evidence'):
        for case in candidates:
            if case.patient_id in seen: continue
            try:
                try: timeline = await engine.raw.get(case.case_id)
                except Exception as exc:
                    rejected.append({'case_id':case.case_id,'reason':'来源读取失败：'+type(exc).__name__}); continue
                if timeline.case_id != case.case_id or timeline.patient_id != case.patient_id or case.patient_id in excluded:
                    raise BoundaryError('宽松来源身份不一致或命中排除患者')
                if timeline.dataset != 'clinical': raise BoundaryError('宽松数据集隔离失败')
                past, future = split(timeline, case.anchor_time, allow_retrospective=True)
                if snapshot_hash(past) != case.snapshot_hash: raise BoundaryError('宽松来源版本已变化')
                observations = [e for e in past if e.kind == 'observation']
                followup = [e for e in future if e.kind == 'observation'
                            and 0 < (comparison_time(e)-case.anchor_time).total_seconds() <= 72*3600]
                if not observations or not followup: raise BoundaryError('宽松候选缺少比较前状态或72小时内后续记录')
                chosen=next((e for e in followup if is_critical(e)),followup[0])
                coverage_audit[case.case_id]=[{'event_id':e.event_id,'selected':e.event_id==chosen.event_id,
                    'critical':is_critical(e),'reason':'selected_history_excerpt' if e.event_id==chosen.event_id else
                    'outside_72h_window' if (comparison_time(e)-case.anchor_time).total_seconds()>72*3600 else 'limited_history_excerpt'} for e in future]
                if any(e['critical'] and not e['selected'] for e in coverage_audit[case.case_id]):
                    coverage_warnings.append('宽松模式只提供有限后续片段；另有关键事件未纳入（含观察窗外事件），不能视为完整后续病程。')
                before = excerpt(observations[-1], case.anchor_time); after = excerpt(chosen, case.anchor_time)
                payload = {'case_id': case.case_id, 'anchor_time': case.anchor_time.isoformat(),
                           'past_state': [before], 'future_events': [after]}
                match=HARD_EVENT.search(after['text'])
                excerpt_start=max(0,match.start()-200) if match else 0
                claim_text=after['text'][excerpt_start:excerpt_start+900]
                claim = Claim(text=claim_text, event_refs=[before['event_id'], after['event_id']],
                              source_refs=list(dict.fromkeys(r['source_id'] for e in [before, after] for r in e['source_refs'])),
                              comparison_topic=TOPIC)
                item = EvidenceSlice(case_id=case.case_id, relevant_similarity=['仅词项相关，未确认可比性'],
                                     important_differences=['临床差异未核查'], future_trajectory=[claim], limitations=LIMITS,
                                     event_refs=claim.event_refs, treatment_refs=[], source_refs=claim.source_refs)
                validate_slice(item, payload, {'TRAJECTORY'})
                new_units = units_from([item], {case.case_id: payload})
                pattern = Pattern(text='历史记录（比较时点后'+str(after.get('relative_days', after['relative_hours']/24))+'天）：'+claim.text,
                                  case_ids=[case.case_id], evidence_refs=[u['id'] for u in new_units], comparison_topic=TOPIC)
                proposal = Bundle(case_useful=True, limitations=[*LIMITS, *LIMITATIONS],
                                  trajectory_branches=[*patterns, pattern],
                                  important_differences=['历史患者与当前患者的临床可比性尚未确认'],
                                  case_evidence_units=[*units, *new_units])
                validate(proposal, excluded)
                if len(proposal.model_dump_json()) > engine.s.max_bundle_chars:
                    raise BoundaryError('宽松来源片段超出经验包预算')
                units.extend(new_units); patterns.append(pattern); selected.append(case)
                timelines.append(timeline); seen.add(case.patient_id)
                if len(selected) == 3: break
            except BoundaryError as exc:
                rejected.append({'case_id': case.case_id, 'reason': str(exc)})
    trace.save('broad_source_rejections', rejected); trace.save('raw_timelines', timelines)
    trace.save('broad_future_selection_audit',coverage_audit)
    trace.diagnostics.update(recalled_count=len(candidates), cited_history_patients=len(selected))
    if not selected:
        return BuildResponse(request_id=req.request_id, trace_id=trace.trace_id, status='NO_USABLE_CASE',
                             reason='宽松召回仍未找到来源和后续记录有效的历史患者，不能补造经验', mode=engine.s.mode)
    bundle = Bundle(case_useful=True, limitations=list(dict.fromkeys([*LIMITS, *LIMITATIONS,*coverage_warnings])), trajectory_branches=patterns,
                    current_patient_alignment=['仅使用截止时点前的当前患者文书召回；临床可比性未确认'],
                    important_differences=['历史患者与当前患者的临床可比性尚未确认'], case_evidence_units=units)
    validate(bundle, excluded); trace.save('08_case_experience_bundle', bundle)
    provenance = {'recall_mode': 'broad', 'data_source': engine.s.public()['source_name'],
                  'analysis_scope': req.analysis_scope, 'case_ids': [c.case_id for c in selected],
                  'anchor_times': {c.case_id: c.anchor_time.isoformat() for c in selected},
                  'limitations': [*LIMITS, *LIMITATIONS], 'comparability': 'UNCONFIRMED',
                  'source_refs': [{'case_id': u['case_id'], 'event_ref': e['event_id'], **r}
                                  for u in units for e in u['events'] for r in e['source_refs']]}
    return BuildResponse(request_id=req.request_id, trace_id=trace.trace_id, status='READY', case_useful=True,
                         reason='已绑定真实历史状态及后续原文；宽松召回不代表已确认可比性或增量价值',
                         case_experience_bundle=bundle, provenance=provenance, mode=engine.s.mode)
