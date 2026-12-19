"""Time and source boundaries are enforced in code, never delegated to an LLM."""
from datetime import timedelta
import hashlib
import json
from .models import Timeline, PastCase


class BoundaryError(ValueError):
    pass


def known_at(event):
    return max(event.occurred_at, event.available_at)


def comparison_time(event):
    return event.occurred_at if event.time_basis=='summary_event_date' else known_at(event)


def split(timeline: Timeline, anchor, allow_retrospective=False, strict_availability=False):
    if strict_availability and (timeline.provenance_kind!='original_timestamped' or any(
            e.availability_basis!='verified_availability' for e in timeline.events)):
        raise BoundaryError('严格历史预测缺少逐事件可获知时间证据')
    if timeline.provenance_kind != 'original_timestamped' and not allow_retrospective:
        raise BoundaryError('回顾性摘要不能构造可信历史时点')
    cutoff=timeline.event_complete_through or timeline.complete_through
    if anchor > cutoff:
        raise BoundaryError('Anchor 超出时间线截止时点')
    clock=comparison_time if timeline.provenance_kind=='retrospective_summary' else known_at
    past = sorted((e for e in timeline.events if clock(e) <= anchor), key=lambda e: (clock(e), e.event_id))
    future = sorted((e for e in timeline.events if clock(e) > anchor), key=lambda e: (clock(e), e.event_id))
    if not past:
        raise BoundaryError('Anchor 前没有可用事件')
    return past, future


def snapshot_hash(events):
    raw = json.dumps([e.model_dump(mode='json') for e in events], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def make_past(timeline, anchor, allow_retrospective=False):
    past, _ = split(timeline, anchor, allow_retrospective)
    refs = {r.source_id: r for e in past for r in e.source_refs}
    return PastCase(case_id=timeline.case_id, patient_id=timeline.patient_id, anchor_time=anchor,
                    past_state=past, source_refs=list(refs.values()), rank=1, similarity_score=0,
                    snapshot_hash=snapshot_hash(past))


def event_payload(event, anchor):
    data={**event.model_dump(mode='json'),
            'relative_hours': (comparison_time(event) - anchor).total_seconds() / 3600,
            'occurred_relative_hours': (event.occurred_at - anchor).total_seconds() / 3600,
            'known_relative_hours': (event.available_at - anchor).total_seconds() / 3600}
    if event.time_basis=='summary_event_date':
        data.update(date_precision='day',available_at_meaning='summary_snapshot_persisted_at',
                    relative_days=(event.occurred_at.date()-anchor.astimezone(event.occurred_at.tzinfo).date()).days)
    return data


def can_use_hourly_event(timeline, event):
    return (timeline.provenance_kind=='original_timestamped' and event.time_basis=='source_timestamp'
            and (timeline.dataset=='synthetic' or any(
                ref.verification_status=='original_record' for ref in event.source_refs)))


def decision_windows(timeline, action_time, action_event_ref=None):
    result = {}
    cutoff = timeline.event_complete_through or timeline.complete_through
    precise = [event for event in timeline.events if can_use_hourly_event(timeline,event)]
    for hours in (6, 24, 48, 72):
        target = action_time + timedelta(hours=hours)
        observations = [e for e in precise if e.kind=='observation' and e.action_status=='UNKNOWN'
                        and action_time < e.occurred_at <= min(target,cutoff) and e.available_at <= target]
        last = max(observations, key=lambda e: e.occurred_at) if observations else None
        co_interventions = sorted((e for e in precise if e.kind=='treatment'
            and e.event_id!=action_event_ref and e.action_status in {'EXECUTED','CONTINUED','STOPPED'}
            and action_time <= e.occurred_at <= min(target,cutoff) and e.available_at<=target),
            key=lambda e:(e.occurred_at,e.event_id))
        result[f'state_{hours}h'] = {
            'target_time': target.isoformat(), 'observed_at': last.occurred_at.isoformat() if last else None,
            'event_ref': last.event_id if last else None, 'text': last.text if last else None,
            'missing': last is None, 'censored': cutoff < target,
            'offset_from_target_hours': (target-last.occurred_at).total_seconds()/3600 if last else None,
            'observation_source_refs': [ref.model_dump(mode='json') for ref in last.source_refs] if last else [],
            'co_intervention_scope': '仅列出可核验到小时的记录，未列出不代表未实施。',
            'co_interventions': [{'event_ref':e.event_id,'occurred_at':e.occurred_at.isoformat(),
                                  'action_status':e.action_status,
                                  'source_refs':[ref.model_dump(mode='json') for ref in e.source_refs]}
                                 for e in co_interventions],
        }
    return result
