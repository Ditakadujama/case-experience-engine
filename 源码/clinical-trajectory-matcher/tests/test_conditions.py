"""Planned conditions must reach retrieval and comparison; priority must reorder fairly.

The 2026-11-30 handover records that LQ012's four planned conditions never reached the
matcher and that a fever question ranked a coma-only case equal to a fever case.  These
tests cover the condition-to-fact mapping, the retrieval of treatment/lab facts when a
condition asks for them, the backward-compatible request contract, and the primary-first
reranking that keeps its evidence.
"""
import pytest

from clinical_matcher.conditions import (audit_conditions, condition_concepts, match_reason,
                                         requested_concepts)
from clinical_matcher.experience_recall import task_focus
from clinical_matcher.models import ExperienceRecallRequest, RequirementCondition
from clinical_matcher.ranking import rerank_candidates
from clinical_matcher.retrieval import documents
from clinical_matcher.trajectory import build_frames, problem_comparison


def condition(topic, priority='support', goals=('DIAGNOSTIC_CLUE',), required=None):
    return RequirementCondition(topic=topic, goals=list(goals),
                                required_topics=list(required or [topic]), priority=priority)


def test_condition_names_match_extracted_concepts_without_renaming_them(make_fact):
    assert match_reason('心动过速', '窦性心动过速') == 'containment'
    assert match_reason('心动过速', '心率增快') == 'lexicon'
    assert match_reason('射血分数降低', '射血分数') == 'containment'
    assert match_reason('心功能不全', '左室收缩功能减低') == 'lexicon'
    # The automatic LQ012 plan names these two; both must reach the query's own facts.
    assert match_reason('左心室收缩功能不全', '射血分数降低') == 'lexicon'
    assert match_reason('急性心肌损伤', '肌钙蛋白I升高') == 'lexicon'
    assert match_reason('发热', '昏迷') is None


def test_condition_concepts_keep_kind_and_supporting_sentence(make_fact):
    facts = [make_fact(concept='窦性心动过速', kind='symptom', quote='心率146次/分，窦性心动过速'),
             make_fact(concept='心率增快', kind='symptom', quote='心率增快至130次/分'),
             make_fact(concept='心动过速', kind='symptom', role='planned', quote='拟复查'),
             make_fact(concept='心动过速', kind='symptom', polarity='absent', quote='无心动过速')]
    matched = condition_concepts('心动过速', facts)
    assert set(matched) == {'窦性心动过速', '心率增快'}
    assert matched['窦性心动过速']['quote'] == '心率146次/分，窦性心动过速'
    assert matched['窦性心动过速']['kind'] == 'symptom'


def test_audit_reports_an_untraced_condition_as_unknown_with_its_first_stage(make_fact):
    facts = [make_fact(concept='窦性心动过速', kind='symptom')]
    rows = audit_conditions([condition('心动过速', 'primary'), condition('射血分数降低')], facts)
    by_topic = {row['topic']: row for row in rows}
    assert by_topic['心动过速']['status'] == 'FOUND_IN_QUERY'
    assert by_topic['心动过速']['first_loss_stage'] is None
    assert by_topic['心动过速']['fact_kinds'] == ['symptom']
    assert by_topic['射血分数降低']['status'] == 'UNKNOWN'
    assert by_topic['射血分数降低']['first_loss_stage'] == 'query_fact_naming'
    assert '保持 UNKNOWN' in by_topic['射血分数降低']['reason']
    assert requested_concepts([condition('心动过速')], facts) == {'窦性心动过速'}


def test_task_focus_brings_a_treatment_condition_into_the_comparison(make_fact):
    facts = [make_fact(concept='气管插管', kind='treatment', state='started', quote='经口气管插管接呼吸机辅助通气'),
             make_fact(concept='发热', kind='symptom', quote='发热38.8℃')]
    assert task_focus(facts, ['发热']) == ['发热']
    focus = task_focus(facts, ['发热'], [condition('经口插管通气', 'primary')])
    assert '气管插管' in focus and '发热' in focus
    assert focus[0] == '气管插管'


def test_documents_index_a_treatment_fact_only_when_it_is_requested(make_fact):
    facts = [make_fact(concept='气管插管', kind='treatment', state='started'),
             make_fact(concept='发热', kind='symptom')]
    assert {doc['concept'] for doc in documents(facts)} == {'发热'}
    assert {doc['concept'] for doc in documents(facts, {'气管插管'})} == {'发热', '气管插管'}


def test_index_scope_can_be_widened_to_the_affected_fact_kinds(make_fact):
    facts = [make_fact(concept='气管插管', kind='treatment', state='started'),
             make_fact(concept='射血分数', kind='lab', value=35.0, unit='%', quote='EF约35%'),
             make_fact(concept='发热', kind='symptom')]
    assert {doc['concept'] for doc in documents(facts)} == {'发热'}
    widened = documents(facts, extra_kinds=['treatment', 'lab'])
    assert {doc['concept'] for doc in widened} == {'发热', '气管插管', '射血分数'}
    from clinical_matcher.models import BuildRequest
    assert BuildRequest(case_ids=['c1'], vectors_only=True).include_kinds == []
    assert BuildRequest(case_ids=['c1'], vectors_only=True,
                        include_kinds=['treatment']).include_kinds == ['treatment']


def test_problem_comparison_counts_a_requested_treatment_state(make_fact):
    query = [make_fact(concept='气管插管', kind='treatment', state='started', quote='经口气管插管接呼吸机辅助通气'),
             make_fact(concept='发热', kind='symptom', quote='发热38.8℃')]
    candidate = [make_fact(1, concept='气管插管', kind='treatment', state='started', quote='经口气管插管接呼吸机辅助通气'),
                 make_fact(1, concept='发热', kind='symptom', quote='发热38.0℃')]
    q = build_frames(query, ['气管插管', '发热'])
    c = build_frames(candidate, ['气管插管', '发热'])
    from clinical_matcher.trajectory import align
    alignment = align(q, c, ['气管插管', '发热'])
    without = problem_comparison(query, candidate, alignment, ['气管插管', '发热'])
    status_without = {item['concept']: item['status'] for item in without['items']}
    assert status_without == {'气管插管': 'missing', '发热': 'matched'}
    with_extra = problem_comparison(query, candidate, alignment, ['气管插管', '发热'], ['气管插管'])
    status_with_extra = {item['concept']: item['status'] for item in with_extra['items']}
    assert status_with_extra == {'气管插管': 'matched', '发热': 'matched'}
    assert with_extra['total'] == 2 and with_extra['matched'] == 2


def test_request_accepts_the_old_payload_and_the_new_conditions():
    base = {'query_patient_id': 'P1', 'anchor_time': '2026-01-02T00:00:00+08:00',
            'documents': [{'document_id': 'd1', 'document_time': '2026-01-01T00:00:00+08:00',
                           'available_at': '2026-01-01T00:00:00+08:00', 'text': '发热38℃'}]}
    legacy = ExperienceRecallRequest.model_validate(base)
    assert legacy.focus_terms == [] and legacy.comparison_requirements == []
    assert legacy.original_question == '' and legacy.comparison_purpose == ''
    enriched = ExperienceRecallRequest.model_validate({**base, 'focus_terms': ['发热'],
                                                       'original_question': '今天发热原因？',
                                                       'comparison_purpose': '寻找相似发热病例',
                                                       'comparison_requirements': [
                                                           {'topic': '发热', 'goals': ['DIAGNOSTIC_CLUE'],
                                                            'required_topics': ['发热'], 'priority': 'primary'}]})
    assert enriched.comparison_requirements[0].priority == 'primary'


async def test_primary_condition_leads_the_reranking(make_fact):
    class Provider:
        async def rerank(self, query, docs):
            return [1.0 if '发热' in query and '发热' in doc else 0.0 for doc in docs]
    cases = {
        'A': {'facts': [make_fact(concept='发热', quote='发热39℃')]},
        'B': {'facts': [make_fact(concept='昏迷', quote='昏迷，呼之不应')]},
        'C': {'facts': [make_fact(concept='发热', quote='发热38.5℃'),
                        make_fact(concept='昏迷', quote='浅昏迷')]},
    }
    query = [make_fact(concept='发热', quote='发热38.8℃'), make_fact(concept='昏迷', quote='昏迷')]
    recalled = [{'case_id': cid, 'fusion_score': 1 / (index + 1), 'channels': {'concept': {'rank': 1, 'score': 1}}}
                for index, cid in enumerate(cases)]
    from dataclasses import replace
    from clinical_matcher.config import Settings
    settings = replace(Settings(), rerank_candidates=8, rerank_query_documents=2, rerank_case_documents=4)
    results, audit = await rerank_candidates(Provider(), settings, query, cases, ['发热', '昏迷'], recalled,
                                             priorities={'发热': 'primary', '昏迷': 'support'})
    assert [row['case_id'] for row in results][:2] == ['A', 'C']
    assert results[-1]['case_id'] == 'B'
    assert audit['primary_concepts'] == ['发热'] and audit['support_concepts'] == ['昏迷']
    first = audit['score_rows'][0]
    assert first['primary_score'] == 1.0 and first['support_score'] == 0.0
    assert {row['case_id']: row['primary_score'] for row in audit['score_rows']} == {'A': 1.0, 'B': 0.0, 'C': 1.0}
