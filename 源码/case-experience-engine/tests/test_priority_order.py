"""Priority of comparison conditions, ordering after comparability, negation-safe splitting.

The 2026-11-30 handover asks that a fever question rank a case with fever evidence above
one that is only similar in coma, that a plan without priorities keeps a documented
compatible behaviour, and that "肺炎不伴休克" is never split into the affirmative 休克.
"""
import pytest

from case_experience.engine import Engine, candidate_display_rows, order_by_priority, priority_scope
from case_experience.models import Applicability, ComparisonRequirement, PastCase, Plan, TopicComparison
from case_experience.plan_topics import repair_plan, split_topic
from case_experience.temporal import make_past
from case_experience.demo import ANCHOR, demo_timelines


def plan_with(priorities, focus=('发热', '昏迷')):
    return Plan(need_case_experience=True, task_description='发热原因', case_goals=['DIAGNOSTIC_CLUE'],
                focus=list(focus), case_utility_query='合成',
                comparison_requirements=[{'topic': topic, 'goals': ['DIAGNOSTIC_CLUE'],
                                          'required_topics': [topic], 'reason': '合成',
                                          'priority': priorities.get(topic, 'support')}
                                         for topic in focus])


def case(identifier, rank):
    timeline = next(demo_timelines(1))
    value = make_past(timeline, ANCHOR)
    value.case_id = identifier
    value.rank = rank
    return value


def check(identifier, relations):
    return Applicability(case_id=identifier, usable=True, question_relevant_similarity=[],
                         important_differences=[], fatal_mismatch=False, fatal_mismatch_reason='',
                         eligible_topics=[topic for topic, relation in relations.items() if relation == 'MATCH'],
                         topic_comparisons=[TopicComparison(topic=topic, relation=relation)
                                            for topic, relation in relations.items()])


def test_priority_defaults_to_support_for_a_plan_without_the_field():
    rule = ComparisonRequirement(topic='发热', goals=['DIAGNOSTIC_CLUE'], required_topics=['发热'], reason='合成')
    assert rule.priority == 'support'
    legacy = {'topic': '发热', 'goals': ['DIAGNOSTIC_CLUE'], 'required_topics': ['发热'], 'reason': '合成'}
    assert ComparisonRequirement.model_validate(legacy).priority == 'support'


def test_plan_validation_keeps_priority_and_rejects_an_unknown_value():
    plan = plan_with({'发热': 'primary'})
    assert [rule.priority for rule in plan.comparison_requirements] == ['primary', 'support']
    with pytest.raises(ValueError):
        plan_with({'发热': 'main'})


def test_legacy_plan_without_priorities_gets_one_deterministic_primary():
    plan = plan_with({})
    assert all(rule.priority == 'support' for rule in plan.comparison_requirements)
    repaired, log = Engine.assign_priorities(plan, '这个病人今天发热的原因是什么？')
    assert [(rule.topic, rule.priority) for rule in repaired.comparison_requirements] == [
        ('发热', 'primary'), ('昏迷', 'support')]
    assert log[0]['action'] == 'priority_fallback_primary' and log[0]['topic'] == '发热'
    assert repaired.comparison_requirements[0].required_topics == ['发热']


def test_legacy_plan_keeps_support_when_the_question_matches_no_target():
    plan = plan_with({})
    repaired, log = Engine.assign_priorities(plan, '请把交班整理成表格')
    assert all(rule.priority == 'support' for rule in repaired.comparison_requirements)
    assert log[0]['action'] == 'priority_default_support'


def test_model_supplied_primary_is_not_overridden():
    plan = plan_with({'昏迷': 'primary'})
    repaired, log = Engine.assign_priorities(plan, '今天发热原因？')
    assert log == []
    assert [rule.priority for rule in repaired.comparison_requirements] == ['support', 'primary']


def test_repair_keeps_priority_through_splitting():
    plan = Plan(need_case_experience=True, task_description='发热原因', case_goals=['DIAGNOSTIC_CLUE'],
                focus=['发热'], case_utility_query='合成',
                comparison_requirements=[{'topic': '发热', 'goals': ['DIAGNOSTIC_CLUE'],
                                          'required_topics': ['发热'], 'reason': '合成', 'priority': 'primary'}])
    repaired, repairs = repair_plan(plan)
    assert repaired is plan and repairs == []
    compound = Plan(need_case_experience=True, task_description='合成', case_goals=['DIAGNOSTIC_CLUE'],
                    focus=['发热伴昏迷'], case_utility_query='合成',
                    comparison_requirements=[{'topic': '发热伴昏迷', 'goals': ['DIAGNOSTIC_CLUE'],
                                              'required_topics': ['发热伴昏迷'], 'reason': '合成',
                                              'priority': 'primary'}])
    repaired, repairs = repair_plan(compound)
    assert [rule.topic for rule in repaired.comparison_requirements] == ['发热', '昏迷']
    assert all(rule.priority == 'primary' for rule in repaired.comparison_requirements)


@pytest.mark.parametrize(('name', 'expected'), [
    ('肺炎不伴休克', ['肺炎不伴休克']),
    ('肺炎伴休克', ['肺炎', '休克']),
    ('脓毒症合并急性肾损伤', ['脓毒症', '急性肾损伤']),
    ('无合并肝功能不全', ['无合并肝功能不全']),
    ('发热、昏迷', ['发热', '昏迷']),
])
def test_split_topic_keeps_a_negated_conjunction_whole(name, expected):
    assert split_topic(name) == expected


def test_negated_topic_is_not_turned_into_an_affirmative_condition():
    plan = Plan(need_case_experience=True, task_description='合成', case_goals=['DIAGNOSTIC_CLUE'],
                focus=['肺炎不伴休克'], case_utility_query='合成',
                comparison_requirements=[{'topic': '肺炎不伴休克', 'goals': ['DIAGNOSTIC_CLUE'],
                                          'required_topics': ['肺炎不伴休克'], 'reason': '合成'}])
    repaired, _ = repair_plan(plan)
    assert [rule.topic for rule in repaired.comparison_requirements] == ['肺炎不伴休克']
    assert '休克' not in {topic for rule in repaired.comparison_requirements for topic in rule.required_topics}


def test_fever_case_ranks_above_a_coma_only_case():
    plan = plan_with({'发热': 'primary'})
    fever = case('CASE_FEVER', 1)
    coma = case('CASE_COMA', 2)
    checks = [check('CASE_COMA', {'发热': 'UNKNOWN', '昏迷': 'MATCH'}),
              check('CASE_FEVER', {'发热': 'MATCH', '昏迷': 'UNKNOWN'})]
    ordered, audit = order_by_priority([fever, coma], checks, plan)
    assert [item.case_id for item in ordered] == ['CASE_FEVER', 'CASE_COMA']
    assert fever.experience_scope == 'primary_verified'
    assert coma.experience_scope == 'partial_similarity'
    assert [row['scope'] for row in audit] == ['primary_verified', 'partial_similarity']


def test_cases_in_the_same_tier_keep_their_original_order():
    plan = plan_with({'发热': 'primary'})
    first = case('CASE_A', 1)
    second = case('CASE_B', 2)
    checks = [check('CASE_A', {'发热': 'MATCH', '昏迷': 'UNKNOWN'}),
              check('CASE_B', {'发热': 'MATCH', '昏迷': 'UNKNOWN'})]
    ordered, _ = order_by_priority([first, second], checks, plan)
    assert [item.case_id for item in ordered] == ['CASE_A', 'CASE_B']


def test_a_conflicting_necessary_condition_removes_the_case_for_this_use():
    plan = plan_with({'发热': 'primary'})
    conflicting = case('CASE_CONFLICT', 1)
    background = case('CASE_BACKGROUND', 2)
    checks = [check('CASE_CONFLICT', {'发热': 'MISMATCH', '昏迷': 'MATCH'}),
              check('CASE_BACKGROUND', {'发热': 'UNKNOWN', '昏迷': 'MATCH'})]
    ordered, audit = order_by_priority([conflicting, background], checks, plan)
    assert [item.case_id for item in ordered] == ['CASE_BACKGROUND']
    assert audit[0]['scope'] == 'excluded'
    assert audit[0]['conflicting_conditions'] == ['发热']


def test_plan_without_priorities_keeps_the_previous_order_and_no_label():
    plan = plan_with({})
    first = case('CASE_A', 1)
    second = case('CASE_B', 2)
    checks = [check('CASE_A', {'发热': 'UNKNOWN', '昏迷': 'UNKNOWN'}),
              check('CASE_B', {'发热': 'MATCH', '昏迷': 'MATCH'})]
    ordered, audit = order_by_priority([first, second], checks, plan)
    assert [item.case_id for item in ordered] == ['CASE_A', 'CASE_B']
    assert [item.experience_scope for item in ordered] == ['', '']
    assert all(row['scope'] == 'unclassified' for row in audit)
    scope, detail = priority_scope(first, checks[0], plan)
    assert scope == 'unclassified' and detail['reason'] == '计划未标主要项'


def test_page_rows_follow_the_verified_order_and_keep_the_interface_rank():
    plan = plan_with({'发热': 'primary'})
    fever = case('CASE_FEVER', 1)
    coma = case('CASE_COMA', 2)
    checks = [check('CASE_COMA', {'发热': 'UNKNOWN', '昏迷': 'MATCH'}),
              check('CASE_FEVER', {'发热': 'MATCH', '昏迷': 'UNKNOWN'})]
    # The interface returned the coma-only case first; the page must not show that order.
    rows = [{'case_id': 'CASE_COMA', 'anchor_time': '2026-01-01T00:00:00', 'rerank_score': .9,
             'matcher_rank': 1},
            {'case_id': 'CASE_FEVER', 'anchor_time': '2026-01-02T00:00:00', 'rerank_score': .8,
             'matcher_rank': 2}]
    _, audit = order_by_priority([coma, fever], checks, plan)
    display = candidate_display_rows(rows, checks, audit)
    assert [row['case_id'] for row in display] == ['CASE_FEVER', 'CASE_COMA']
    assert [row['display_position'] for row in display] == [1, 2]
    assert [row['matcher_rank'] for row in display] == [2, 1]
    assert [row['experience_scope'] for row in display] == ['primary_verified', 'partial_similarity']
    assert all(row['comparable'] for row in display)


def test_interface_rank_survives_a_candidate_dropped_at_the_bridge():
    """The 2026-11-30 (third) handover: A(1), B(2 rejected), C(3) -> C keeps 接口第3位."""
    plan = plan_with({})
    first = case('CASE_A', 1)
    third = case('CASE_C', 2)
    checks = [check('CASE_A', {'发热': 'MATCH', '昏迷': 'UNKNOWN'}),
              check('CASE_C', {'发热': 'MATCH', '昏迷': 'UNKNOWN'})]
    rows = [{'case_id': 'CASE_A', 'anchor_time': '2026-01-01T00:00:00', 'rerank_score': .9,
             'matcher_rank': 1},
            {'case_id': 'CASE_C', 'anchor_time': '2026-01-03T00:00:00', 'rerank_score': .7,
             'matcher_rank': 3}]
    _, audit = order_by_priority([first, third], checks, plan)
    display = candidate_display_rows(rows, checks, audit)
    assert [row['case_id'] for row in display] == ['CASE_A', 'CASE_C']
    assert [row['display_position'] for row in display] == [1, 2]
    assert [row['matcher_rank'] for row in display] == [1, 3]


def test_row_without_an_interface_rank_does_not_invent_one():
    """Local/history candidates have no matcher rank; their list index is not a rank."""
    plan = plan_with({})
    first = case('CASE_LOCAL_A', 1)
    second = case('CASE_LOCAL_B', 2)
    checks = [check('CASE_LOCAL_A', {'发热': 'MATCH'}), check('CASE_LOCAL_B', {'发热': 'MATCH'})]
    rows = [{'case_id': 'CASE_LOCAL_A', 'anchor_time': '2026-01-01T00:00:00', 'rerank_score': .9},
            {'case_id': 'CASE_LOCAL_B', 'anchor_time': '2026-01-02T00:00:00', 'rerank_score': .7}]
    _, audit = order_by_priority([first, second], checks, plan)
    display = candidate_display_rows(rows, checks, audit)
    assert [row['display_position'] for row in display] == [1, 2]
    assert [row['matcher_rank'] for row in display] == [None, None]


def test_case_that_failed_comparability_is_marked_not_comparable():
    plan = plan_with({'发热': 'primary'})
    failed = Applicability(case_id='CASE_FAILED', usable=False, question_relevant_similarity=[],
                           important_differences=[], fatal_mismatch=False, fatal_mismatch_reason='',
                           eligible_topics=[],
                           topic_comparisons=[TopicComparison(topic='发热', relation='UNKNOWN')])
    passed = check('CASE_OK', {'发热': 'MATCH'})
    rows = [{'case_id': 'CASE_FAILED', 'anchor_time': '2026-01-01T00:00:00', 'rerank_score': .9,
             'matcher_rank': 1},
            {'case_id': 'CASE_OK', 'anchor_time': '2026-01-02T00:00:00', 'rerank_score': .7,
             'matcher_rank': 2}]
    # Comparability removes the failed case before ordering, so the audit has only CASE_OK.
    _, audit = order_by_priority([case('CASE_OK', 2)], [failed, passed], plan)
    display = candidate_display_rows(rows, [failed, passed], audit)
    assert [row['case_id'] for row in display] == ['CASE_OK', 'CASE_FAILED']
    assert display[1]['experience_scope'] == 'not_comparable'
    assert display[1]['display_position'] is None and display[1]['comparable'] is False
    assert display[1]['scope_reason']


def test_excluded_case_is_still_listed_with_its_reason_and_no_position():
    plan = plan_with({'发热': 'primary'})
    conflicting = case('CASE_CONFLICT', 1)
    background = case('CASE_BACKGROUND', 2)
    checks = [check('CASE_CONFLICT', {'发热': 'MISMATCH', '昏迷': 'MATCH'}),
              check('CASE_BACKGROUND', {'发热': 'UNKNOWN', '昏迷': 'MATCH'})]
    rows = [{'case_id': 'CASE_CONFLICT', 'anchor_time': '2026-01-01T00:00:00', 'rerank_score': .9,
             'matcher_rank': 1},
            {'case_id': 'CASE_BACKGROUND', 'anchor_time': '2026-01-02T00:00:00', 'rerank_score': .7,
             'matcher_rank': 2}]
    _, audit = order_by_priority([conflicting, background], checks, plan)
    display = candidate_display_rows(rows, checks, audit)
    assert [row['case_id'] for row in display] == ['CASE_BACKGROUND', 'CASE_CONFLICT']
    assert [row['display_position'] for row in display] == [1, None]
    excluded = display[1]
    assert excluded['experience_scope'] == 'excluded'
    assert excluded['comparable'] is False
    assert '必要条件相反' in excluded['scope_reason']
    assert excluded['matcher_rank'] == 1
