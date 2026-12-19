"""A necessary condition must not restate a literal measurement of the current patient.

The automatic plan audited on 2026-11-14 listed "超敏C反应蛋白206.17mg/L" and
"降钙素原0.22ng/mL" among the conditions a historical patient has to satisfy before its
experience may be cited. `enforce_requirements` authorises a target only when every
condition reaches MATCH, so such a condition demands an identical numeric value from
another patient and can only ever be UNKNOWN. The planner prompt already forbade the
form; these tests pin the programmatic enforcement.

Goal-shaped target names are deliberately not enforced lexically: the audited plan also
labelled its targets "昏迷伴发热的病因鉴别" and "发热伴炎症指标升高的病程演变", which are
never judged MATCH, but a keyword list would also reject existing fixtures such as
"CRRT治疗路径". That part stays a prompt-level instruction.
"""
import pytest
from pydantic import ValidationError

from case_experience.models import Plan


def plan(**overrides):
    payload = {'need_case_experience': True, 'task_description': 'test',
               'case_goals': ['TRAJECTORY'], 'case_utility_query': 'test',
               'focus': ['昏迷伴有创通气'],
               'comparison_requirements': [
                   {'topic': '昏迷伴有创通气', 'goals': ['TRAJECTORY'], 'reason': 'test',
                    'required_topics': ['昏迷伴有创通气', '有创通气']}]}
    payload.update(overrides)
    return payload


def test_state_shaped_plan_is_accepted():
    assert Plan.model_validate(plan()).focus == ['昏迷伴有创通气']


@pytest.mark.parametrize('condition', [
    '超敏C反应蛋白206.17mg/L',
    '降钙素原0.22ng/mL',
    '乳酸脱氢酶466U/L',
    '体温最高38.5℃',
    '血压150/45mmHg',
    '心率最高167次/分',
])
def test_literal_measurement_condition_is_rejected(condition):
    with pytest.raises(ValidationError, match='不能写入当前患者的精确测量值'):
        Plan.model_validate(plan(comparison_requirements=[
            {'topic': '昏迷伴有创通气', 'goals': ['TRAJECTORY'], 'reason': 'test',
             'required_topics': ['昏迷伴有创通气', condition]}]))


def test_literal_measurement_focus_is_rejected():
    with pytest.raises(ValidationError, match='不能写入当前患者的精确测量值'):
        Plan.model_validate(plan(focus=['降钙素原0.22ng/mL'], comparison_requirements=[
            {'topic': '降钙素原0.22ng/mL', 'goals': ['TRAJECTORY'], 'reason': 'test',
             'required_topics': ['降钙素原0.22ng/mL']}]))


def test_qualitative_lab_condition_is_still_allowed():
    model = Plan.model_validate(plan(comparison_requirements=[
        {'topic': '昏迷伴有创通气', 'goals': ['TRAJECTORY'], 'reason': 'test',
         'required_topics': ['超敏C反应蛋白升高', '降钙素原水平']}]))
    assert model.comparison_requirements[0].required_topics == ['超敏C反应蛋白升高', '降钙素原水平']


def test_audited_automatic_plan_is_rejected():
    """The plan actually produced for LQ217 on 2026-11-13 must not validate."""
    audited = {
        'need_case_experience': True, 'task_description': '发热原因',
        'case_goals': ['TRAJECTORY', 'DIAGNOSTIC_CLUE'], 'case_utility_query': '发热原因',
        'focus': ['昏迷伴发热的病因鉴别', '发热伴炎症指标升高的病程演变'],
        'comparison_requirements': [
            {'topic': '昏迷伴发热的病因鉴别', 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
             'required_topics': ['昏迷伴发热的病因鉴别', '腰椎穿刺术已执行',
                                 '超敏C反应蛋白206.17mg/L', '降钙素原0.22ng/mL']},
            {'topic': '发热伴炎症指标升高的病程演变', 'goals': ['TRAJECTORY'], 'reason': 'test',
             'required_topics': ['发热伴炎症指标升高的病程演变', '气管切开有创通气',
                                 '超敏C反应蛋白206.17mg/L', '降钙素原0.22ng/mL']}]}
    with pytest.raises(ValidationError, match='不能写入当前患者的精确测量值'):
        Plan.model_validate(audited)


def test_frozen_plan_topics_still_validate():
    """The frozen plan that authorised 11 cases keeps validating unchanged."""
    model = Plan.model_validate({
        'need_case_experience': True, 'task_description': '发热原因',
        'case_goals': ['TRAJECTORY'], 'case_utility_query': '发热原因',
        'focus': ['发热原因', '昏迷伴有创通气'],
        'comparison_requirements': [
            {'topic': '发热原因', 'goals': ['TRAJECTORY'], 'reason': 'test',
             'required_topics': ['发热', '超敏C反应蛋白升高', '降钙素原水平']},
            {'topic': '昏迷伴有创通气', 'goals': ['TRAJECTORY'], 'reason': 'test',
             'required_topics': ['昏迷', '有创通气']}]})
    assert model.focus == ['发热原因', '昏迷伴有创通气']


def test_qualitative_states_without_numbers_still_validate():
    model = Plan.model_validate(plan(comparison_requirements=[
        {'topic': '昏迷伴有创通气', 'goals': ['TRAJECTORY'], 'reason': 'test',
         'required_topics': ['体温升高', '炎症指标升高', '有创通气']}]))
    assert model.comparison_requirements[0].required_topics == ['体温升高', '炎症指标升高', '有创通气']
