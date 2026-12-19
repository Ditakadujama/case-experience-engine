"""Budgeted event selection with explicit coverage and omission accounting."""
import re

from .temporal import comparison_time, event_payload

# Conservative retention: a mention is retained for review, never asserted true
# merely because this expression matches. Source negation stays verbatim.
HARD_EVENT = re.compile(r'死亡|去世|心搏骤停|心跳骤停|心脏骤停|抢救|复苏|转出|转科|出院|手术|插管|ECMO|CRRT|透析|气管切开|休克|大出血|栓塞|梗死|器官衰竭|支持升级|严重并发症|重大并发症', re.I)


def is_critical(event):
    return event.kind == 'outcome' or bool(HARD_EVENT.search(event.text))


def select_events(events, anchor, *, focus=(), max_chars=20000):
    """Retain hard events first, then task-related and remaining source events.

    Never deduplicate by day/type: distinct same-day states remain distinct.
    Every supplied event receives a selection decision, including over-budget
    critical events. Full source events are saved separately in raw_timelines.
    """
    rows = []
    for event in events:
        score = sum(bool(term) and term in event.text for term in focus)
        rows.append((event, is_critical(event), score))
    ranked = sorted(rows, key=lambda row: (
        -row[1], -row[2], comparison_time(row[0]), row[0].event_id))
    selected = []; decisions = []; size = 0; seen = set()
    for event, critical, score in ranked:
        cost = len(event.text) + sum(len(r.quote) for r in event.source_refs)
        if event.event_id in seen:
            reason = 'duplicate_event_id'; included = False
        elif size + cost > max_chars:
            reason = 'budget_exceeded'; included = False
        else:
            reason = 'critical_event' if critical else 'question_related' if score else 'within_budget'
            included = True; size += cost; selected.append(event)
        seen.add(event.event_id)
        decisions.append(dict(event_id=event.event_id, selected=included,
            critical=critical, reason=reason, relevance_score=score, source_chars=cost))
    critical_total = sum(row['critical'] for row in decisions)
    omitted_critical = [row['event_id'] for row in decisions if row['critical'] and not row['selected']]
    selected.sort(key=lambda event: (comparison_time(event), event.event_id))
    return {
        'events': [{**event_payload(event, anchor), 'excerpt_truncated': False} for event in selected],
        'decisions': decisions,
        'coverage': {'total':len(events), 'selected':len(selected),
            'critical_total':critical_total, 'critical_selected':critical_total-len(omitted_critical),
            'omitted_critical_event_ids':omitted_critical,
            'warning':'关键事件因预算未进入模型输入；不能声称后续资料完整。' if omitted_critical else '',
            'omitted_count':len(events)-len(selected)},
    }


def fit_future_inputs(envelopes, audits, max_chars):
    """Fit actual serialized model inputs, preserving whole events and audit trails.

    Envelopes share the case dictionaries used by extraction and decision calls.
    Removing events is monotone, so fitting one envelope cannot enlarge another.
    """
    import json
    from .temporal import BoundaryError

    for envelope in envelopes:
        while len(json.dumps(envelope, ensure_ascii=False, default=str)) > max_chars:
            choices = []
            for case in envelope['cases']:
                decisions = {row['event_id']: row for row in audits[case['case_id']]['decisions']}
                for event in case['future_events']:
                    decision = decisions[event['event_id']]
                    choices.append((decision['critical'], decision['relevance_score'],
                        -len(json.dumps(event, ensure_ascii=False, default=str)),
                        event['event_id'], case, event, decision))
            if not choices:
                raise BoundaryError('当前上下文及病例来源元数据超过模型输入预算，无法纳入后续事件')
            *_, case, event, decision = min(choices, key=lambda row: row[:4])
            case['future_events'].remove(event)
            decision.update(selected=False, reason='serialized_input_budget')
            coverage = case['future_coverage']
            coverage['selected'] -= 1
            coverage['omitted_count'] += 1
            if decision['critical']:
                coverage['critical_selected'] -= 1
                coverage['omitted_critical_event_ids'].append(event['event_id'])
            coverage['warning'] = '后续事件因完整模型输入预算未全部纳入；遗漏已留档，不能声称病程完整。'
