from datetime import timedelta

import pytest

from case_experience.demo import ANCHOR, sample_request
from case_experience.engine import current_input
from case_experience.matcher_retriever import query_documents
from case_experience.temporal import BoundaryError


@pytest.mark.parametrize('offset', range(100))
def test_later_availability_is_rejected_even_with_earlier_document_date(offset):
    req=sample_request()
    req.query_anchor_time=ANCHOR+timedelta(days=offset)
    req.current_patient_key_context.patient_summary=f'[DOC {ANCHOR.isoformat()} 病程]\n后补诊断'
    meta=req.current_patient_key_context.source_metadata['patient_summary']
    meta.available_time=req.query_anchor_time+timedelta(seconds=1)
    with pytest.raises(BoundaryError,match='之后才可获知'):
        query_documents(req)
    with pytest.raises(BoundaryError,match='之后才可获知'):
        current_input(req)


def test_undated_context_is_not_silently_stamped_as_known_at_anchor():
    req=sample_request()
    req.current_patient_key_context.source_metadata={}
    with pytest.raises(BoundaryError,match='缺少来源'):
        current_input(req)


def test_structured_items_also_require_source_availability():
    req=sample_request()
    del req.current_patient_key_context.source_metadata['current_structured_state']
    with pytest.raises(BoundaryError,match='缺少来源'):
        query_documents(req)


def test_retrospective_context_is_explicitly_allowed_as_retrospective_only():
    req=sample_request();req.analysis_scope='retrospective_summary'
    req.current_patient_key_context.source_metadata={}
    payload=current_input(req)
    assert payload['ANALYSIS_SCOPE']=='retrospective_summary'
    assert payload['SOURCE_LIMITATIONS']


def test_document_timestamp_is_not_verified_historical_availability():
    req=sample_request();req.analysis_scope='strict_historical'
    for meta in req.current_patient_key_context.source_metadata.values():
        meta.time_basis='document_timestamp'
    with pytest.raises(BoundaryError,match='首次可获知'):
        current_input(req)


def test_strict_request_is_not_silently_downgraded():
    from case_experience.config import Settings
    from case_experience.engine import Engine
    engine=Engine(Settings(mode='live',source_kind='icu_summary'),None,None,None)
    req=sample_request();req.analysis_scope='strict_historical'
    assert engine.source_request(req).analysis_scope=='strict_historical'


@pytest.mark.asyncio
async def test_strict_request_rejects_summary_backend_before_model_call(tmp_path):
    from case_experience.config import Settings
    from case_experience.engine import Engine
    engine=Engine(Settings(mode='live',source_kind='icu_summary',runs_dir=tmp_path),None,None,None)
    req=sample_request();req.analysis_scope='strict_historical'
    response=await engine.build(req)
    assert response.status=='FAILED'
    assert '累计摘要不能' in response.reason


def test_strict_split_rejects_unverified_or_document_times():
    from case_experience.demo import demo_timelines
    from case_experience.temporal import split
    timeline=next(demo_timelines(1))
    with pytest.raises(BoundaryError,match='可获知时间证据'):
        split(timeline,ANCHOR,strict_availability=True)
    for event in timeline.events:event.availability_basis='verified_availability'
    past,future=split(timeline,ANCHOR,strict_availability=True)
    assert all(e.available_at<=ANCHOR for e in past)
    assert all(e.available_at>ANCHOR for e in future)


@pytest.mark.asyncio
@pytest.mark.parametrize('use_case',[False,True])
async def test_invalid_current_context_returns_audited_failure_without_model(tmp_path,use_case):
    import json
    from case_experience.config import Settings
    from case_experience.engine import Engine
    from case_experience.models import AnswerRequest
    engine=Engine(Settings(mode='demo',runs_dir=tmp_path),None,None,None)
    req=AnswerRequest(**sample_request().model_dump(),use_case=use_case)
    req.current_patient_key_context.source_metadata={}
    result=await engine.answer(req)
    assert result['status']=='FAILED' and result['answer'] is None
    assert '缺少来源' in result['reason']
    saved=json.loads((tmp_path/result['trace_id']/'answer_response.json').read_text())
    assert saved==result


def test_strict_summary_rejected_on_every_public_entry_before_dependencies(tmp_path):
    from fastapi.testclient import TestClient
    from case_experience.app import create_app
    from case_experience.config import Settings

    request = sample_request().model_dump(mode='json')
    request['analysis_scope'] = 'strict_historical'
    for metadata in request['current_patient_key_context']['source_metadata'].values():
        metadata['time_basis'] = 'verified_availability'
    with TestClient(create_app(Settings(mode='live',source_kind='icu_summary',
                                       runs_dir=tmp_path, source_db_name='synthetic'))) as client:
        for route in ('build', 'plan', 'answer', 'cross-check', 'matcher/recall'):
            result = client.post('/case-experience/v1/'+route, json=request)
            if route in ('cross-check', 'matcher/recall'):
                assert result.status_code == 422
                assert '严格历史预测' in result.json()['detail']
            else:
                assert result.status_code == 200
                assert result.json()['status'] == 'FAILED'
                assert result.json().get('answer') is None


def test_retrospective_unknown_availability_stays_unknown_in_model_and_recall_inputs():
    req=sample_request();req.analysis_scope='retrospective_summary'
    req.current_patient_key_context.source_metadata={}
    docs=query_documents(req)
    assert docs and all(d['available_at'] is None and d['availability_basis']=='unknown' for d in docs)
    assert all(d['source_version'] is None for d in docs)
    payload=current_input(req)
    assert payload['CURRENT_DOCUMENT_PROVENANCE']
    assert all(d['available_at'] is None and 'text' not in d for d in payload['CURRENT_DOCUMENT_PROVENANCE'])


@pytest.mark.parametrize('scope',['historical_document_time','strict_historical'])
def test_summary_snapshot_cannot_be_relabelled_as_historically_known(scope):
    req=sample_request();req.analysis_scope=scope
    for meta in req.current_patient_key_context.source_metadata.values():
        meta.time_basis='summary_snapshot'
    with pytest.raises(BoundaryError):current_input(req)
