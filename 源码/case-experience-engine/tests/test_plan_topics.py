"""Plan topics are repaired to single states before comparability.

The audited automatic LQ217 plans of 2026-11-26 joined two states into one target and
listed routine inflammatory markers as hard conditions of a diagnostic goal; both make
every case ineligible although the separate states matched.  These tests pin the repair
and check that it never turns UNKNOWN into MATCH, because it only rewrites plan topics.
"""
import pytest

from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.demo import DemoModels, sample_request
from case_experience.engine import Engine
from case_experience.models import Plan
from case_experience.plan_topics import repair_plan, split_topic


def plan(**overrides):
    payload = {'need_case_experience': True, 'task_description': '发热原因',
               'case_goals': ['DIAGNOSTIC_CLUE'], 'case_utility_query': '发热原因',
               'focus': ['昏迷伴气管切开有创通气'],
               'comparison_requirements': [
                   {'topic': '昏迷伴气管切开有创通气', 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
                    'required_topics': ['昏迷状态', '气管切开有创通气']}]}
    payload.update(overrides)
    return Plan.model_validate(payload)


@pytest.mark.parametrize('name,parts', [
    ('昏迷伴气管切开有创通气', ['昏迷', '气管切开有创通气']),
    ('发热伴炎症指标升高', ['发热', '炎症指标升高']),
    ('呼吸衰竭、心力衰竭', ['呼吸衰竭', '心力衰竭']),
    ('感染合并休克', ['感染', '休克']),
    ('呼吸衰竭', ['呼吸衰竭']),
    ('伴发热', ['伴发热']),
    # A negated conjunction is one state; splitting it would invent an affirmative 休克.
    ('肺炎不伴休克', ['肺炎不伴休克']),
    ('无合并感染', ['无合并感染']),
    ('呼吸衰竭不伴休克、心力衰竭', ['呼吸衰竭不伴休克', '心力衰竭']),
])
def test_split_topic(name, parts):
    assert split_topic(name) == parts


def test_joined_target_becomes_one_target_per_state():
    repaired, repairs = repair_plan(plan())
    assert repaired.focus == ['昏迷', '气管切开有创通气']
    assert [rule.topic for rule in repaired.comparison_requirements] == repaired.focus
    assert {'topic': '昏迷伴气管切开有创通气', 'action': 'split_target',
            'components': ['昏迷', '气管切开有创通气']} in repairs


def test_restated_component_condition_is_folded():
    """A prerequisite that restates a component with a suffix is the same state."""
    repaired, repairs = repair_plan(plan())
    rules = {rule.topic: rule for rule in repaired.comparison_requirements}
    assert rules['昏迷'].required_topics == ['昏迷']
    assert rules['气管切开有创通气'].required_topics == ['气管切开有创通气']
    assert {'topic': '昏迷伴气管切开有创通气', 'action': 'fold_restated_condition',
            'condition': '昏迷状态', 'component': '昏迷'} in repairs


def test_genuine_extra_condition_stays_with_every_component():
    repaired, _ = repair_plan(plan(comparison_requirements=[
        {'topic': '昏迷伴气管切开有创通气', 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
         'required_topics': ['昏迷状态', '气管切开有创通气', '腰椎穿刺术已执行']}]))
    rules = {rule.topic: rule for rule in repaired.comparison_requirements}
    assert rules['昏迷'].required_topics == ['昏迷', '腰椎穿刺术已执行']
    assert rules['气管切开有创通气'].required_topics == ['气管切开有创通气', '腰椎穿刺术已执行']


def test_routine_marker_is_dropped_for_diagnostic_goal():
    repaired, repairs = repair_plan(plan(
        focus=['发热伴炎症指标升高'],
        comparison_requirements=[{'topic': '发热伴炎症指标升高', 'goals': ['DIAGNOSTIC_CLUE'],
            'reason': 'test', 'required_topics': ['发热', 'CRP升高', 'PCT轻度升高']}]))
    rules = {rule.topic: rule for rule in repaired.comparison_requirements}
    assert repaired.focus == ['发热', '炎症指标升高']
    assert rules['发热'].required_topics == ['发热']
    assert {'topic': '发热', 'action': 'drop_routine_marker', 'dropped': ['CRP升高', 'PCT轻度升高']} in repairs


def test_routine_marker_is_kept_for_treatment_goal():
    repaired, repairs = repair_plan(plan(
        case_goals=['TREATMENT_PATH'], focus=['感染性休克'],
        comparison_requirements=[{'topic': '感染性休克', 'goals': ['TREATMENT_PATH'], 'reason': 'test',
            'required_topics': ['感染性休克', 'CRP升高', '升压药使用']}]))
    rules = {rule.topic: rule for rule in repaired.comparison_requirements}
    assert rules['感染性休克'].required_topics == ['感染性休克', 'CRP升高', '升压药使用']
    assert repairs == []


def test_single_state_plan_is_unchanged():
    original = plan(focus=['发热'], comparison_requirements=[
        {'topic': '发热', 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
         'required_topics': ['发热', '昏迷']}])
    repaired, repairs = repair_plan(original)
    assert repaired is original and repairs == []


def test_repaired_plan_still_validates_shape():
    repaired, _ = repair_plan(plan(
        focus=['昏迷伴气管切开有创通气', '发热伴炎症指标升高'],
        comparison_requirements=[
            {'topic': '昏迷伴气管切开有创通气', 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
             'required_topics': ['昏迷状态', '气管切开有创通气']},
            {'topic': '发热伴炎症指标升高', 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
             'required_topics': ['发热', 'CRP升高', 'PCT轻度升高']}]))
    assert repaired.focus == ['昏迷', '气管切开有创通气', '发热', '炎症指标升高']
    assert {rule.topic for rule in repaired.comparison_requirements} == set(repaired.focus)


@pytest.mark.asyncio
async def test_engine_plan_returns_repaired_topics_and_records_repair(tmp_path):
    class Planner(DemoModels):
        async def call(self, stage, payload, schema, trace, reasoner=False):
            if stage == 'planner':
                return plan()
            return await super().call(stage, payload, schema, trace, reasoner)

    settings = Settings(mode='demo', runs_dir=tmp_path)
    engine = Engine(settings, None, None, Planner())
    request = sample_request()
    trace = Trace(tmp_path, request.request_id, settings)
    planned = await engine.plan(request, trace)
    assert planned.focus == ['昏迷', '气管切开有创通气']
    saved = (trace.path / '01a_plan_topic_repairs.json').read_text()
    assert 'split_target' in saved


def test_target_requiring_every_other_target_is_reduced_to_its_own_state():
    """Audited automatic plan of 2026-11-26 (run v13): every target repeated all three."""
    topics = ['发热', '昏迷', '气管切开有创通气']
    repaired, repairs = repair_plan(plan(
        focus=topics,
        comparison_requirements=[{'topic': topic, 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
                                 'required_topics': list(topics)} for topic in topics]))
    assert {rule.topic: rule.required_topics for rule in repaired.comparison_requirements} == {
        topic: [topic] for topic in topics}
    assert {repair['action'] for repair in repairs} == {'drop_cross_target_conditions'}


def test_partial_cross_target_condition_is_kept():
    repaired, repairs = repair_plan(plan(
        focus=['发热', '昏迷'],
        comparison_requirements=[
            {'topic': '发热', 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
             'required_topics': ['发热', '昏迷']},
            {'topic': '昏迷', 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
             'required_topics': ['昏迷']}]))
    rules = {rule.topic: rule.required_topics for rule in repaired.comparison_requirements}
    assert rules['发热'] == ['发热', '昏迷']
    assert repairs == []


def eligible_topics(repaired, relations):
    """Run the production eligibility rule over one synthetic source judgment per topic."""
    from case_experience.applicability import enforce_requirements
    from case_experience.models import Applicability, TopicComparison

    rows = [TopicComparison(topic=topic, relation=relation) for topic, relation in relations.items()]
    checked = Applicability(case_id='H', usable=True, topic_comparisons=rows,
        question_relevant_similarity=[], important_differences=[],
        fatal_mismatch=False, fatal_mismatch_reason='')
    return enforce_requirements(checked, repaired)


TREATMENT_COMPOUND = {
    'case_goals': ['TREATMENT_PATH'],
    'focus': ['感染性休克伴乳酸升高'],
    'comparison_requirements': [
        {'topic': '感染性休克伴乳酸升高', 'goals': ['TREATMENT_PATH'], 'reason': 'test',
         'required_topics': ['感染性休克', '乳酸升高']}]}


def test_compound_treatment_target_keeps_every_condition():
    """Splitting the name must not turn "both states" into "either state suffices".

    Automatic treatment plans join a state with its own precondition.  Granting the
    treatment path from the one component that matched would authorize experience on a
    case where the other necessary condition is unknown or opposite.
    """
    repaired, repairs = repair_plan(plan(**TREATMENT_COMPOUND))
    assert repaired.focus == ['感染性休克', '乳酸升高']
    rules = {rule.topic: rule.required_topics for rule in repaired.comparison_requirements}
    assert rules == {'感染性休克': ['感染性休克', '乳酸升高'],
                     '乳酸升高': ['感染性休克', '乳酸升高']}
    assert {'topic': '感染性休克伴乳酸升高', 'action': 'split_target',
            'components': ['感染性休克', '乳酸升高']} in repairs

    blocked = eligible_topics(repaired, {'感染性休克': 'MATCH', '乳酸升高': 'UNKNOWN'})
    assert blocked.eligible_topics == []
    assert blocked.topic_blocks == {'感染性休克': ['乳酸升高：UNKNOWN'],
                                    '乳酸升高': ['乳酸升高：UNKNOWN']}

    mismatched = eligible_topics(repaired, {'感染性休克': 'MATCH', '乳酸升高': 'MISMATCH'})
    assert mismatched.eligible_topics == []
    assert mismatched.fatal_mismatch is True


def test_treatment_target_passes_when_every_condition_matches():
    repaired, _ = repair_plan(plan(**TREATMENT_COMPOUND))
    passed = eligible_topics(repaired, {'感染性休克': 'MATCH', '乳酸升高': 'MATCH'})
    assert passed.eligible_topics == ['感染性休克', '乳酸升高']
    assert passed.topic_blocks == {}


def test_response_pattern_compound_target_keeps_every_condition():
    repaired, _ = repair_plan(plan(
        case_goals=['RESPONSE_PATTERN'],
        focus=['去甲肾上腺素依赖伴乳酸下降'],
        comparison_requirements=[{'topic': '去甲肾上腺素依赖伴乳酸下降',
            'goals': ['RESPONSE_PATTERN'], 'reason': 'test',
            'required_topics': ['去甲肾上腺素依赖', '乳酸下降']}]))
    rules = {rule.topic: rule.required_topics for rule in repaired.comparison_requirements}
    assert rules == {'去甲肾上腺素依赖': ['去甲肾上腺素依赖', '乳酸下降'],
                     '乳酸下降': ['去甲肾上腺素依赖', '乳酸下降']}
    assert eligible_topics(repaired, {'去甲肾上腺素依赖': 'MATCH',
                                      '乳酸下降': 'UNKNOWN'}).eligible_topics == []


def test_mixed_goal_compound_target_keeps_the_treatment_conditions():
    """A target used for both treatment and diagnosis keeps what treatment requires."""
    repaired, _ = repair_plan(plan(
        case_goals=['DIAGNOSTIC_CLUE', 'TREATMENT_PATH'],
        focus=['感染性休克伴乳酸升高'],
        comparison_requirements=[{'topic': '感染性休克伴乳酸升高',
            'goals': ['DIAGNOSTIC_CLUE', 'TREATMENT_PATH'], 'reason': 'test',
            'required_topics': ['感染性休克', '乳酸升高']}]))
    rules = {rule.topic: rule.required_topics for rule in repaired.comparison_requirements}
    assert all(set(rule) == {'感染性休克', '乳酸升高'} for rule in rules.values())
    assert eligible_topics(repaired, {'感染性休克': 'MATCH',
                                      '乳酸升高': 'UNKNOWN'}).eligible_topics == []


def test_cross_target_conditions_are_kept_for_treatment_targets():
    """The audited copy-paste cleanup must not run before treatment use is decided.

    Dropping the conditions every treatment target repeats would leave each path
    authorized by its own state alone, although the shared preconditions are what the
    treatment decision depends on.
    """
    topics = ['感染性休克', '乳酸升高', '升压药维持']
    repaired, repairs = repair_plan(plan(
        case_goals=['TREATMENT_PATH'], focus=topics,
        comparison_requirements=[{'topic': topic, 'goals': ['TREATMENT_PATH'],
                                  'reason': 'test', 'required_topics': list(topics)}
                                 for topic in topics]))
    rules = {rule.topic: set(rule.required_topics) for rule in repaired.comparison_requirements}
    assert all(rule == set(topics) for rule in rules.values())
    assert [repair['action'] for repair in repairs] == ['skip_cross_target_conditions_for_treatment']
    assert eligible_topics(repaired, {'感染性休克': 'MATCH', '乳酸升高': 'UNKNOWN',
                                      '升压药维持': 'MATCH'}).eligible_topics == []


def test_cross_target_condition_dropped_only_for_non_treatment_targets():
    """A uniform group that contains a treatment target is left whole."""
    repaired, repairs = repair_plan(plan(
        case_goals=['DIAGNOSTIC_CLUE', 'TREATMENT_PATH'],
        focus=['感染性休克', '乳酸升高'],
        comparison_requirements=[
            {'topic': '感染性休克', 'goals': ['DIAGNOSTIC_CLUE'], 'reason': 'test',
             'required_topics': ['感染性休克', '乳酸升高']},
            {'topic': '乳酸升高', 'goals': ['TREATMENT_PATH'], 'reason': 'test',
             'required_topics': ['感染性休克', '乳酸升高']}]))
    rules = {rule.topic: set(rule.required_topics) for rule in repaired.comparison_requirements}
    assert rules == {'感染性休克': {'感染性休克', '乳酸升高'},
                     '乳酸升高': {'感染性休克', '乳酸升高'}}
    assert [repair['action'] for repair in repairs] == ['skip_cross_target_conditions_for_treatment']


def test_non_treatment_compound_still_grants_each_separate_state():
    """Unchanged LQ217 behaviour: a diagnostic target may be met by its own state."""
    repaired, _ = repair_plan(plan())
    passed = eligible_topics(repaired, {'昏迷': 'MATCH', '气管切开有创通气': 'UNKNOWN'})
    assert passed.eligible_topics == ['昏迷']
