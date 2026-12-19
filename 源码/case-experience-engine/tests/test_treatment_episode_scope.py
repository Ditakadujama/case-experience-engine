"""A treatment episode may only cite a topic verified as a treatment item for that case.

Audited on 2026-11-26 (LQ012/LQ044): every case passed comparability for a topic that the
plan tagged TRAJECTORY/RISK_SIGNAL, no case passed a topic tagged TREATMENT_PATH, and the
extraction still returned rows marked comparable.  One such row used to raise for the whole
batch, so the run produced no matrix at all.  These tests pin the split: a topic verified
only for another goal, a topic outside the case's comparable set, or a case with no verified
treatment item keeps the case/point pair with a recorded reason, while a valid treatment
topic keeps its row usable.  Source, action and timing checks stay fatal.
"""
import json

import pytest

from case_experience.adapters import LocalTimelineClient
from case_experience.config import Settings
from case_experience.demo import DemoModels, demo_timelines, sample_request
from case_experience.engine import Engine, accept_episode_topic
from case_experience.index import SliceIndex
from case_experience.models import EpisodeDraft, Plan

DIAGNOSTIC_TOPIC = '乳酸持续偏高'
TREATMENT_TOPIC = '尿量减少'


@pytest.fixture
def settings(tmp_path):
    return Settings(mode='demo', data_dir=tmp_path / 'data', runs_dir=tmp_path / 'runs', timeout_ms=10000)


@pytest.fixture
def engine(settings):
    index = SliceIndex(settings.data_dir / 'demo-index.sqlite3')
    for timeline in demo_timelines(24):
        index.ingest(timeline)
    return Engine(settings, index, LocalTimelineClient(index), DemoModels())


def trace_file(settings, response, name):
    return json.loads((settings.runs_dir / response.trace_id / (name + '.json')).read_text())


def split_goal_plan():
    """One comparable topic serves trajectory, the other is the treatment item."""
    return Plan.model_validate({
        'need_case_experience': True, 'task_description': '治疗方案复盘',
        'case_goals': ['TRAJECTORY', 'TREATMENT_PATH'], 'case_utility_query': '治疗方案复盘',
        'focus': [DIAGNOSTIC_TOPIC, TREATMENT_TOPIC],
        'comparison_requirements': [
            {'topic': DIAGNOSTIC_TOPIC, 'goals': ['TRAJECTORY'], 'reason': '合成检查',
             'required_topics': [DIAGNOSTIC_TOPIC]},
            {'topic': TREATMENT_TOPIC, 'goals': ['TREATMENT_PATH'], 'reason': '合成检查',
             'required_topics': [TREATMENT_TOPIC]}]})


def case_number(case_id):
    return int(case_id.rsplit('_', 1)[1])


@pytest.mark.asyncio
async def test_pairs_without_a_verified_treatment_topic_are_kept_and_marked(engine, settings):
    original = engine.models.call

    async def model(stage, payload, schema, trace, **kwargs):
        if stage == 'planner':
            return split_goal_plan()
        result = await original(stage, payload, schema, trace, **kwargs)
        if stage == 'applicability':
            # Even cases match the trajectory topic, odd cases the treatment topic.
            for item in result.cases:
                chosen = TREATMENT_TOPIC if case_number(item.case_id) % 2 else DIAGNOSTIC_TOPIC
                for row in item.topic_comparisons:
                    row.topic = chosen
        return result

    engine.models.call = model
    response = await engine.build(sample_request('如何回顾治疗方案？'))
    assert response.status == 'READY'
    episodes = trace_file(settings, response, '07_decision_episodes')
    eligible = {row['case_id'] for row in trace_file(settings, response, '04_applicability')
                if row['usable'] and not row['fatal_mismatch']}
    assert len(episodes) == len(eligible) and len(eligible) >= 4
    assert {(ep['case_id'], ep['decision_point_id']) for ep in episodes} == {
        (case_id, 'D1') for case_id in eligible}
    blocked = [ep for ep in episodes if case_number(ep['case_id']) % 2 == 0]
    usable = [ep for ep in episodes if case_number(ep['case_id']) % 2 == 1]
    assert blocked and usable
    assert all(ep['comparable'] is False for ep in blocked)
    assert {ep['comparability_note'] for ep in blocked} == {'no_verified_treatment_topic'}
    assert all(ep['comparable'] is True for ep in usable)
    assert {ep['comparability_note'] for ep in usable} == {''}


@pytest.mark.asyncio
async def test_verified_treatment_topics_are_passed_to_the_extraction(engine):
    original = engine.models.call
    seen = {}

    async def model(stage, payload, schema, trace, **kwargs):
        if stage == 'planner':
            return split_goal_plan()
        if stage == 'episodes':
            seen['topics'] = {case['case_id']: case['verified_treatment_topics']
                              for case in payload['cases']}
            seen['comparable'] = {case['case_id']: case['comparable_topics']
                                  for case in payload['cases']}
        if stage == 'evidence':
            # The list belongs to the decision extraction only; the evidence input must not
            # grow an extra key, so the audited evidence-stage behaviour stays comparable.
            seen['evidence_case_keys'] = sorted(payload['cases'][0])
        result = await original(stage, payload, schema, trace, **kwargs)
        if stage == 'applicability':
            for item in result.cases:
                chosen = TREATMENT_TOPIC if case_number(item.case_id) % 2 else DIAGNOSTIC_TOPIC
                for row in item.topic_comparisons:
                    row.topic = chosen
        return result

    engine.models.call = model
    response = await engine.build(sample_request('如何回顾治疗方案？'))
    assert response.status == 'READY'
    assert seen['topics']
    assert 'verified_treatment_topics' not in seen['evidence_case_keys']
    for case_id, topics in seen['topics'].items():
        assert topics == ([TREATMENT_TOPIC] if case_number(case_id) % 2 else [])
        assert set(topics) <= set(seen['comparable'][case_id])


@pytest.mark.asyncio
async def test_comparable_row_outside_the_verified_topics_is_recorded_not_fatal(engine, settings):
    original = engine.models.call

    async def model(stage, payload, schema, trace, **kwargs):
        result = await original(stage, payload, schema, trace, **kwargs)
        if stage == 'episodes':
            for episode in result.episodes:
                episode.comparison_topic = '未给定的项目'
        return result

    engine.models.call = model
    response = await engine.build(sample_request('如何回顾治疗方案？'))
    assert response.status == 'READY'
    episodes = trace_file(settings, response, '07_decision_episodes')
    assert episodes and all(ep['comparable'] is False for ep in episodes)
    assert {ep['comparability_note'] for ep in episodes} == {'topic_outside_comparable_topics'}
    rejected = trace_file(settings, response, 'decision_episode_topic_rejections')
    assert len(rejected) == len(episodes)
    assert {row['topic'] for row in rejected} == {'未给定的项目'}


@pytest.mark.asyncio
async def test_default_treatment_plan_keeps_comparable_rows_usable(engine, settings):
    response = await engine.build(sample_request('如何回顾治疗方案？'))
    assert response.status == 'READY'
    episodes = trace_file(settings, response, '07_decision_episodes')
    assert episodes and all(ep['comparable'] is True for ep in episodes)
    assert {ep['comparability_note'] for ep in episodes} == {''}


def draft(comparable=True, topic=TREATMENT_TOPIC):
    return EpisodeDraft(case_id='C1', decision_point_id='D1', comparison_topic=topic,
        comparable=comparable, state_at_anchor='合成状态', action_category='DEFER_OR_NONE',
        action='未见行动记录，不能证明未实施', action_event_ref=None, decision_documented=False,
        documented_reason='', co_intervention_refs=[], next_major_action_ref=None,
        source_refs=[])


def test_accept_episode_topic_keeps_a_verified_treatment_topic():
    accepted, note = accept_episode_topic(draft(), [DIAGNOSTIC_TOPIC, TREATMENT_TOPIC], [TREATMENT_TOPIC])
    assert accepted.comparable is True and note == ''


def test_accept_episode_topic_downgrades_a_topic_verified_for_another_goal():
    accepted, note = accept_episode_topic(draft(topic=DIAGNOSTIC_TOPIC),
        [DIAGNOSTIC_TOPIC, TREATMENT_TOPIC], [TREATMENT_TOPIC])
    assert accepted.comparable is False and note == 'topic_not_verified_for_treatment'
    empty, note = accept_episode_topic(draft(topic=DIAGNOSTIC_TOPIC), [DIAGNOSTIC_TOPIC], [])
    assert empty.comparable is False and note == 'no_verified_treatment_topic'


def test_accept_episode_topic_records_a_topic_outside_the_comparable_set():
    accepted, note = accept_episode_topic(draft(topic='未给定的项目'), [DIAGNOSTIC_TOPIC], [TREATMENT_TOPIC])
    assert accepted.comparable is False and note == 'topic_outside_comparable_topics'


def test_accept_episode_topic_leaves_a_non_comparable_row_alone():
    original = draft(comparable=False, topic='')
    accepted, note = accept_episode_topic(original, [DIAGNOSTIC_TOPIC], [])
    assert accepted is original and note == ''
