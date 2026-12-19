from datetime import timedelta

import pytest

from case_experience.demo import ANCHOR, demo_timelines
from case_experience.event_selection import select_events
from case_experience.engine import bounded_events


def event(day, text, identifier=None):
    value=next(demo_timelines(1)).events[0].model_copy(deep=True)
    value.event_id=identifier or f'D{day}'
    value.occurred_at=value.available_at=ANCHOR+timedelta(days=day)
    value.text=text;value.source_refs[0].quote=text
    return value


@pytest.mark.parametrize('text',['死亡','转出ICU','接受重大手术','开始ECMO支持','出现严重并发症'])
def test_late_critical_event_is_retained(text):
    events=[event(day,'平稳') for day in range(1,8)]+[event(8,text)]
    selected=bounded_events(events,ANCHOR)
    assert any(row['event_id']=='D8' for row in selected)
    assert len(selected)==8


def test_same_day_same_type_does_not_discard_deterioration():
    events=[event(1,'平稳','morning'),event(1,'晚间休克','evening')]
    result=select_events(events,ANCHOR)
    assert {e['event_id'] for e in result['events']}=={'morning','evening'}


def test_budget_prioritizes_critical_and_accounts_for_every_omission():
    events=[event(1,'背景'*100),event(8,'死亡')]
    result=select_events(events,ANCHOR,max_chars=10)
    assert [e['event_id'] for e in result['events']]==['D8']
    assert {r['event_id'] for r in result['decisions']}=={'D1','D8'}
    assert result['coverage']['critical_selected']==1
    assert next(r for r in result['decisions'] if r['event_id']=='D1')['reason']=='budget_exceeded'


def test_unavoidable_critical_omission_has_explicit_warning():
    result=select_events([event(8,'死亡'+'记录'*100)],ANCHOR,max_chars=10)
    assert result['events']==[]
    assert result['coverage']['omitted_critical_event_ids']==['D8']
    assert result['coverage']['warning']


def test_question_relevance_has_priority_after_critical_events():
    result=select_events([event(1,'一般记录'),event(2,'肾功能异常')],ANCHOR,
                         focus=['肾功能'],max_chars=10)
    assert [e['event_id'] for e in result['events']]==['D2']
    assert result['decisions'][0]['reason']=='question_related'


def test_serialized_budget_counts_metadata_and_keeps_critical_with_omission_audit():
    import json
    from case_experience.event_selection import fit_future_inputs
    events=[event(1,'一般记录','ordinary'),event(2,'死亡','critical')]
    events[0].source_refs[0].source_system='长来源元数据'*400
    selection=select_events(events,ANCHOR)
    case={'case_id':'C','future_events':selection['events'],'future_coverage':selection['coverage']}
    envelope={'current':'当前资料','cases':[case]}
    audits={'C':{'decisions':selection['decisions'],'coverage':selection['coverage']}}
    fit_future_inputs([envelope],audits,2400)
    assert len(json.dumps(envelope,ensure_ascii=False))<=2400
    assert [row['event_id'] for row in case['future_events']]==['critical']
    assert next(row for row in audits['C']['decisions'] if row['event_id']=='ordinary')['reason']=='serialized_input_budget'
    assert case['future_coverage']['warning']
    assert case['future_coverage']['omitted_count']==1


def test_serialized_budget_warns_when_even_critical_event_cannot_fit():
    from case_experience.event_selection import fit_future_inputs
    from case_experience.temporal import BoundaryError
    selected=select_events([event(1,'死亡','critical')],ANCHOR)
    case={'case_id':'C','future_events':selected['events'],'future_coverage':selected['coverage']}
    audits={'C':{'decisions':selected['decisions'],'coverage':selected['coverage']}}
    fit_future_inputs([{'cases':[case]}],audits,650)
    assert not case['future_events']
    assert case['future_coverage']['omitted_critical_event_ids']==['critical']
    with pytest.raises(BoundaryError,match='来源元数据'):
        fit_future_inputs([{'current':'过长资料'*1000,'cases':[case]}],audits,650)
