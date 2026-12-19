"""The page must show the interface's rank, not the position left after bridge filtering.

2026-11-30 (third) handover, item 2: the matcher returns A, B, C; the bridge rejects B for
its source version; the experience service used to enumerate the surviving rows, so C's
interface rank 3 appeared as 2.  These tests run the real build path with a real
MatcherRetriever and read ``diagnostics.candidate_cases`` plus the bridge audit.
"""
from datetime import datetime, timedelta, timezone

import pytest

from case_experience.config import Settings
from case_experience.demo import DemoModels, sample_request
from case_experience.engine import Engine
from case_experience.matcher_retriever import MatcherRetriever
from case_experience.models import Event, SourceRef, Timeline
from case_experience.temporal import BoundaryError

ZONE = timezone(timedelta(hours=8))


def timeline_for(patient):
    case_id = f'CASE_{patient}'

    def event(name, hours, kind, text):
        eid = f'{case_id}_{name}'
        moment = datetime(2025, 12, 31, 12, tzinfo=ZONE) + timedelta(hours=hours)
        return Event(event_id=eid, occurred_at=moment, available_at=moment, kind=kind, text=text,
                     clinical_phase='观察', time_basis='source_timestamp',
                     source_refs=[SourceRef(source_id=eid + '_src', version='v1', record_id=eid,
                                            field='note', quote=text)])

    return Timeline(case_id=case_id, patient_id=patient, dataset='synthetic',
                    provenance_kind='original_timestamped',
                    complete_through=datetime(2026, 1, 3, tzinfo=ZONE),
                    events=[event('past', 0, 'observation', '循环支持期间乳酸持续偏高，尿量减少。'),
                            event('future', 30, 'observation', '复查乳酸下降，尿量回升。')])


async def test_bridge_rejection_does_not_renumber_the_survivors(tmp_path):
    timelines = {name: timeline_for(name) for name in ('A', 'B', 'C')}
    proofs = {name: {'record_id': name, 'patient_id': name, 'summary_through_date': '2026-01-02'}
              for name in timelines}

    def candidate(patient, score):
        return {'patient_id': patient, 'anchor_date': '2026-01-01',
                'source_snapshot': proofs[patient], 'alignment': {'score': score},
                'rerank_score': score}

    class Matcher:
        async def recall(self, payload):
            return {'api_version': 'experience-recall-v1', 'source': 'test_db.icu_disease_summary',
                    'job_id': 'job', 'recalled': 3, 'eligible_cases': 100, 'unindexed_cases': 0,
                    'candidates': [candidate('A', .9), candidate('B', .8), candidate('C', .7)]}

    class Source:
        async def get_with_snapshot(self, patient):
            if patient == 'B':
                raise BoundaryError('摘要版本无法读取')
            return timelines[patient], proofs[patient]

        async def get(self, case_id):
            return timelines[case_id[-1]]

    settings = Settings(mode='demo', data_dir=tmp_path / 'data', runs_dir=tmp_path / 'runs',
                        timeout_ms=10000)
    retriever = MatcherRetriever(Settings(source_kind='icu_summary', source_db_name='test_db'),
                                 Matcher(), Source())
    engine = Engine(settings, None, Source(), DemoModels(), retriever=retriever)

    response = await engine.build(sample_request())
    assert response.status == 'READY', response.reason
    diagnostics = response.diagnostics
    assert diagnostics['matcher_bridge_rank_gaps'] == [2]
    assert diagnostics['matcher_bridge_dispositions'] == {'kept': 2, 'source_rejected': 1,
                                                          'duplicate_patient': 0}
    # The bridge order keeps what the interface returned, including the rejected rank.
    assert [(row['case_id'], row['matcher_rank'])
            for row in diagnostics['candidate_cases_bridge_order']] == [('CASE_A', 1), ('CASE_C', 3)]
    rows = diagnostics['candidate_cases']
    assert [(row['case_id'], row['display_position'], row['matcher_rank']) for row in rows] == [
        ('CASE_A', 1, 1), ('CASE_C', 2, 3)]
    assert all(row['experience_scope'] == 'primary_verified' for row in rows)
    # The audit names the dropped interface rank and why it was dropped.
    import json
    audit = json.loads((settings.runs_dir / response.trace_id / 'matcher_bridge_audit.json').read_text())
    assert [(entry['matcher_rank'], entry['disposition']) for entry in audit] == [
        (1, 'kept'), (2, 'source_rejected'), (3, 'kept')]
    assert audit[1]['reason'] == '摘要版本无法读取'
