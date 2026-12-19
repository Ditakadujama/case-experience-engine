from datetime import date, datetime

import pytest

from case_experience.summary_source import parse_summary
from case_experience.treatment_status import classify_action


TARGETS = ['抗生素治疗', 'CRRT治疗', 'ECMO治疗', '呼吸机治疗', '肝素治疗',
           '抗感染治疗', '机械通气治疗', '血管活性药治疗', '引流治疗', '透析治疗',
           '输注治疗', '升压治疗', '手术治疗', '插管治疗', 'RRT治疗',
           '无创通气治疗', '有创通气治疗', '低分子肝素治疗', '抗生素输注', '胸腔引流']


@pytest.mark.parametrize('target', TARGETS)
@pytest.mark.parametrize('prefix,status', [
    ('已给予','EXECUTED'), ('未给予','NOT_PERFORMED'), ('拟开始','PLANNED'),
    ('停用','STOPPED'), ('继续','CONTINUED'),
])
def test_action_status_and_executable_reference(target, prefix, status):
    sentence = prefix + target
    timeline = parse_summary(dict(id='synthetic', patient_id='synthetic',
        summary_through_date=date(2026,1,1), generated_at=datetime(2026,1,2),
        post_transfer_condition='2026-01-01：' + sentence + '。'))
    actions = [e for e in timeline.events if '_TX' in e.event_id]
    assert len(actions) == 1
    event = actions[0]
    assert event.action_status == status
    assert sentence in event.source_refs[0].quote
    assert bool(event.treatment_ref) == (status in {'EXECUTED','CONTINUED','STOPPED'})
    assert (event.kind == 'treatment') == bool(event.treatment_ref)


@pytest.mark.parametrize('text', [
    '未停止CRRT治疗', '必要时给予抗生素治疗', '是否开始CRRT治疗待核实',
    '若恶化给予CRRT治疗', 'CRRT治疗情况不详', '禁止给予肝素治疗',
    '未给予抗生素治疗但已开始CRRT治疗', '未予抗生素治疗后给予CRRT治疗',
])
def test_uncertain_or_mixed_actions_are_not_execution(text):
    assert classify_action(text) == 'UNKNOWN'


@pytest.mark.parametrize('text,status', [
    ('未开始CRRT治疗','NOT_PERFORMED'), ('取消CRRT治疗','CANCELLED'),
    ('不予抗生素治疗','NOT_PERFORMED'), ('暂缓CRRT治疗','PLANNED'),
])
def test_remaining_nonexecution_states(text, status):
    assert classify_action(text) == status


@pytest.mark.parametrize('target',TARGETS)
@pytest.mark.parametrize('prefix',['未见给予','没有记录实施','拒绝给予','不考虑实施','并非未给予'])
def test_unrecognized_negative_scope_never_becomes_executed(target,prefix):
    assert classify_action(prefix+target)=='UNKNOWN'


def test_mixed_sentence_keeps_independent_actions_and_quotes():
    timeline = parse_summary(dict(id='synthetic', patient_id='synthetic',
        summary_through_date=date(2026,1,1), generated_at=datetime(2026,1,2),
        post_transfer_condition='2026-01-01：未给予抗生素治疗，继续CRRT治疗。'))
    actions = [e for e in timeline.events if '_TX' in e.event_id]
    assert [e.action_status for e in actions] == ['NOT_PERFORMED','CONTINUED']
    assert [e.text for e in actions if e.treatment_ref] == ['继续CRRT治疗']
