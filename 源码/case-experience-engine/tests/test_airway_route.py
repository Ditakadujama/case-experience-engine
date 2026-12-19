"""Airway route is not ventilation mode: comparability needs explicit routes on both sides.

The 2026-11-30 handover records that LQ217's fifth-ranked case only said "SPN-CPAP 通气",
which names a mode and no route.  These tests fix the three-state acceptance (current side
"气管切开有创通气" against three historical sides), the fever control, the planned/removed
wording cases, and the requirement that the correction runs through the production
comparability entry point rather than only in a helper.
"""
import pytest

from case_experience.applicability import (airway_correction, airway_routes, bind_source_selections,
                                           current_observation_book, past_observation_book,
                                           validate_comparison, SourceCaseSelection)
from case_experience.demo import ANCHOR, demo_timelines, sample_request
from case_experience.engine import model_past
from case_experience.models import GroundedApplicability
from case_experience.temporal import make_past

TOPIC = '气管切开有创通气'


def build(current='气管切开有创通气', historical='气管切开有创通气', rows=None):
    req = sample_request()
    req.current_patient_key_context.patient_summary = current
    payload = model_past(make_past(next(demo_timelines(1)), ANCHOR))
    event = payload['past_state'][0]
    event['text'] = historical
    event['source_refs'][0]['quote'] = historical
    if rows is None:
        rows = [{'topic': TOPIC, 'relation': 'MATCH', 'current_observation': current,
                 'past_observation': historical}]
    for row in rows:
        if row.get('past_observation'):
            row.setdefault('past_event_ref', event['event_id'])
    item = GroundedApplicability(case_id=payload['case_id'], topic_comparisons=rows)
    return validate_comparison(item, req, payload, [row['topic'] for row in rows]), payload, req


def test_route_tokens_never_treat_a_mode_as_a_route():
    assert airway_routes('SPN-CPAP 通气')[0] == set()
    assert airway_routes('机械通气，SIMV 模式')[0] == set()
    assert airway_routes('有创通气')[0] == set()
    assert airway_routes('气管切开有创通气')[0] == {'tracheostomy'}
    assert airway_routes('经口气管插管接呼吸机')[0] == {'orotracheal'}
    assert airway_routes('经鼻高流量吸氧')[0] == {'noninvasive'}


def test_planned_and_removed_route_wording_is_not_an_implemented_route():
    implemented, excluded = airway_routes('拟行气管切开')
    assert implemented == set() and excluded['tracheostomy'] == '仅拟行'
    implemented, excluded = airway_routes('气管切开已拔除，改经鼻高流量')
    assert implemented == {'noninvasive'}
    assert excluded['tracheostomy'] == '已拔除或已更换'


@pytest.mark.parametrize(('historical', 'expected'), [
    ('SPN-CPAP 通气', 'UNKNOWN'),
    ('经口插管有创通气', 'MISMATCH'),
    ('气管切开有创通气', 'MATCH'),
])
def test_three_state_acceptance_with_model_match(historical, expected):
    result, _, _ = build(historical=historical)
    row = result.topic_comparisons[0]
    assert row.relation == expected
    assert row.model_relation == 'MATCH'
    if expected == 'MATCH':
        assert row.program_correction == ''
    else:
        assert row.model_relation != row.relation
        assert row.program_correction.startswith('原判断MATCH改为' + expected)
    assert row.current_observation == '气管切开有创通气'
    assert row.past_observation == historical
    assert '气道途径' in row.reason


def test_airway_unknown_does_not_block_a_separately_supported_fever_topic():
    result, _, _ = build(current='气管切开有创通气；发热39℃',
                         historical='SPN-CPAP 通气；发热38.5℃',
                         rows=[{'topic': TOPIC, 'relation': 'MATCH',
                                'current_observation': '气管切开有创通气',
                                'past_observation': 'SPN-CPAP 通气'},
                               {'topic': '发热', 'relation': 'MATCH',
                                'current_observation': '发热39℃',
                                'past_observation': '发热38.5℃'}])
    airway, fever = result.topic_comparisons
    assert airway.relation == 'UNKNOWN'
    assert fever.relation == 'MATCH'
    assert result.usable and not result.fatal_mismatch
    assert any(text.startswith('发热：') for text in result.question_relevant_similarity)
    assert any('气管切开有创通气：信息未知' in text for text in result.important_differences)


def test_program_never_upgrades_an_unknown_to_match():
    result, _, _ = build(historical='气管切开有创通气',
                         rows=[{'topic': TOPIC, 'relation': 'UNKNOWN',
                                'current_observation': '气管切开有创通气',
                                'past_observation': '气管切开有创通气'}])
    row = result.topic_comparisons[0]
    assert row.relation == 'UNKNOWN'
    assert row.model_relation == 'UNKNOWN'
    assert row.program_correction == ''


def test_route_difference_only_affects_the_airway_topic_and_blocks_that_target():
    from case_experience.applicability import enforce_requirements
    from case_experience.models import Plan
    result, _, _ = build(current='气管切开有创通气；发热39℃',
                         historical='经口插管有创通气；发热38.5℃',
                         rows=[{'topic': TOPIC, 'relation': 'MATCH',
                                'current_observation': '气管切开有创通气',
                                'past_observation': '经口插管有创通气'},
                               {'topic': '发热', 'relation': 'MATCH',
                                'current_observation': '发热39℃',
                                'past_observation': '发热38.5℃'}])
    assert result.topic_comparisons[0].relation == 'MISMATCH'
    plan = Plan(need_case_experience=True, task_description='气道与发热合成检查',
                case_goals=['DIAGNOSTIC_CLUE'], focus=[TOPIC, '发热'], case_utility_query='合成',
                comparison_requirements=[
                    {'topic': TOPIC, 'goals': ['DIAGNOSTIC_CLUE'], 'required_topics': [TOPIC], 'reason': '合成'},
                    {'topic': '发热', 'goals': ['DIAGNOSTIC_CLUE'], 'required_topics': ['发热'], 'reason': '合成'}])
    enforced = enforce_requirements(result.model_copy(deep=True), plan)
    assert enforced.eligible_topics == ['发热']
    assert TOPIC in enforced.topic_blocks


def test_production_binding_entry_applies_the_route_correction():
    req = sample_request()
    req.current_patient_key_context.patient_summary = '气管切开有创通气'
    payload = model_past(make_past(next(demo_timelines(1)), ANCHOR))
    event = payload['past_state'][0]
    event['text'] = 'SPN-CPAP 通气'
    event['source_refs'][0]['quote'] = event['text']
    current = current_observation_book(req)
    past = past_observation_book(payload)
    current_ref = next(key for key, value in current.items() if '气管切开' in value['text'])
    past_ref = next(key for key, value in past.items() if 'SPN-CPAP' in value['text'])
    item = SourceCaseSelection(case_id=payload['case_id'], topic_comparisons=[
        {'topic': TOPIC, 'relation': 'MATCH', 'current_observation_ref': current_ref,
         'past_observation_ref': past_ref}])
    checked, errors = bind_source_selections(item, req, payload, [TOPIC], current, past)
    assert errors == []
    assert checked.topic_comparisons[0].relation == 'UNKNOWN'
    assert checked.topic_comparisons[0].model_relation == 'MATCH'
    assert not checked.usable


def test_negated_removed_and_generic_route_wording_is_not_an_implemented_route():
    implemented, excluded = airway_routes('未行气管切开')
    assert implemented == set() and excluded['tracheostomy'] == '否定提及'
    implemented, excluded = airway_routes('无需气管插管，予无创通气')
    assert implemented == {'noninvasive'} and excluded['endotracheal'] == '否定提及'
    implemented, excluded = airway_routes('已拔除气管导管')
    assert implemented == set() and excluded['endotracheal'] == '已拔除或已更换'
    # Negating the removal means the tube is still in place, not that it was taken out.
    assert airway_routes('未拔除气管插管')[0] == {'endotracheal'}


@pytest.mark.parametrize(('historical', 'implemented', 'excluded'), [
    ('今日改为经口气管插管', {'orotracheal'}, None),
    ('气管切开已拔除，改为经口气管插管', {'orotracheal'}, {'tracheostomy': '已拔除或已更换'}),
    ('计划改为经口气管插管', set(), {'orotracheal': '仅拟行'}),
    ('已拔除气管导管', set(), {'endotracheal': '已拔除或已更换'}),
    # "改为" after the route noun still closes the route it follows, not the new one.
    ('由气管插管改为气管切开', {'tracheostomy'}, {'endotracheal': '已拔除或已更换'}),
    ('经口气管插管改为气管切开', {'tracheostomy'}, {'orotracheal': '已拔除或已更换'}),
])
def test_switch_to_wording_keeps_the_new_route_and_drops_the_old_one(historical, implemented, excluded):
    found, dropped = airway_routes(historical)
    assert found == implemented
    assert excluded is None or dropped == excluded


@pytest.mark.parametrize(('historical', 'model', 'expected'), [
    ('今日改为经口气管插管', 'MISMATCH', 'MISMATCH'),
    ('气管切开已拔除，改为经口气管插管', 'MISMATCH', 'MISMATCH'),
    ('计划改为经口气管插管', 'MISMATCH', 'UNKNOWN'),
    ('已拔除气管导管', 'MISMATCH', 'UNKNOWN'),
])
def test_switched_route_reaches_the_production_entry_with_the_expected_relation(historical, model, expected):
    """The four fixed rows of the 2026-11-30 (third) handover, through validate_comparison."""
    result, _, _ = build(historical=historical,
                         rows=[{'topic': TOPIC, 'relation': model,
                                'current_observation': '气管切开有创通气',
                                'past_observation': historical}])
    row = result.topic_comparisons[0]
    assert row.relation == expected
    assert row.model_relation == model
    if model == expected:
        # A model MISMATCH that agrees with the implemented routes must be preserved.
        assert row.program_correction == ''
        assert row.relation == 'MISMATCH'
    else:
        assert row.program_correction.startswith('原判断' + model + '改为' + expected)
    assert row.current_observation == '气管切开有创通气'
    assert row.past_observation == historical
    assert '气道途径' in row.reason


def test_program_reads_the_switched_route_even_when_the_model_says_unknown():
    """An explicitly implemented new route is compared, not left unknown."""
    result, _, _ = build(historical='今日改为经口气管插管',
                         rows=[{'topic': TOPIC, 'relation': 'UNKNOWN',
                                'current_observation': '气管切开有创通气',
                                'past_observation': '今日改为经口气管插管'}])
    row = result.topic_comparisons[0]
    assert row.relation == 'MISMATCH'
    assert row.model_relation == 'UNKNOWN'
    assert row.program_correction.startswith('原判断UNKNOWN改为MISMATCH')
    assert not result.usable and result.fatal_mismatch


@pytest.mark.parametrize(('current', 'historical', 'model', 'expected'), [
    ('气管切开有创通气', '未行气管切开', 'MATCH', 'UNKNOWN'),
    ('气管切开有创通气', '已拔除气管导管', 'UNKNOWN', 'UNKNOWN'),
    ('经口气管插管', '气管插管', 'UNKNOWN', 'UNKNOWN'),
])
def test_boundary_route_wording_stays_unknown_through_the_production_entry(current, historical, model, expected):
    result, _, _ = build(current=current, historical=historical,
                         rows=[{'topic': TOPIC, 'relation': model,
                                'current_observation': current, 'past_observation': historical}])
    row = result.topic_comparisons[0]
    assert row.relation == expected
    assert row.model_relation == model
    assert not result.usable
    if model != expected:
        assert row.program_correction.startswith('原判断' + model + '改为' + expected)


def test_explicit_routes_still_conflict_and_a_generic_name_never_does():
    assert airway_correction(TOPIC, '气管切开有创通气', '气管插管、SIMV(VC)+PS机械通气')[0] == 'MISMATCH'
    assert airway_correction(TOPIC, '气管切开有创通气', '经口插管有创通气')[0] == 'MISMATCH'
    assert airway_correction(TOPIC, '经口气管插管', '经鼻气管插管')[0] == 'MISMATCH'
    assert airway_correction(TOPIC, '经口气管插管', '气管插管')[0] == 'UNKNOWN'
    assert airway_correction(TOPIC, '气管插管', '经口气管插管')[0] == 'UNKNOWN'
    assert airway_correction(TOPIC, '气管切开有创通气', '气管切开有创通气')[0] == 'MATCH'


def test_non_airway_topic_is_untouched_by_the_route_check():
    assert airway_correction('发热', '发热39℃', '发热38.5℃') is None
    assert airway_correction('心功能不全', 'EF 35%', 'EF 40%') is None
