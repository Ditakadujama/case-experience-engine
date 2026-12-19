import json
import time
from dataclasses import replace

import pymysql
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel,ValidationError

from clinical_matcher.app import create_app,safe_error
from clinical_matcher.config import Settings
from clinical_matcher.providers import ProviderError
from clinical_matcher.public_errors import public_job

SECRET='SYNTHETIC_RECORD_INPUT_8675'


class TestPayload(BaseModel):
    __test__=False
    quantity:int


def validation_error():
    try:TestPayload.model_validate({'quantity':SECRET})
    except ValidationError as exc:return exc
    raise AssertionError('Test needs an invalid synthetic input')


@pytest.mark.parametrize('exc',[ValueError(SECRET),ProviderError('extract 接口 HTTP 420 '+SECRET),validation_error(),pymysql.OperationalError(1045,SECRET)])
def test_public_errors_never_echo_untrusted_exception_values(exc):
    message=safe_error(exc)
    assert SECRET not in message
    assert message


@pytest.mark.parametrize('exc,expected',[
    (ProviderError('extract 接口要求校园网/VPN访问（HTTP 420）；请连接后重试'),'HTTP 420'),
    (ProviderError('embedding 接口 HTTP 503'),'HTTP 503'),
    (ValueError('候选不属于本次结果'),'候选不属于本次结果')])
def test_known_operational_errors_keep_actionable_public_messages(exc,expected):
    assert expected in safe_error(exc)


def test_background_job_keeps_schema_error_codes_without_input_echo(tmp_path,monkeypatch):
    import clinical_matcher.experience_recall as module
    async def fail(*args,**kwargs):raise validation_error()
    monkeypatch.setattr(module,'recall',fail)
    settings=replace(Settings(),database=tmp_path/'db')
    with TestClient(create_app(settings)) as client:
        response=client.post('/api/experience-recall',json={'query_patient_id':'SYNTHETIC_QUERY',
            'anchor_time':'2026-01-02T00:00:00+08:00','documents':[{
                'document_id':'SYNTHETIC_DOC','document_time':'2026-01-01T00:00:00+08:00',
                'available_at':'2026-01-01T01:00:00+08:00','availability_basis':'synthetic','text':'合成输入。'}]})
        assert response.status_code==202
        job_id=response.json()['job_id']
        for _ in range(100):
            job=client.get('/api/jobs/'+job_id).json()
            if job['status']=='failed':break
            time.sleep(.02)
        assert job['status']=='failed'
        assert SECRET not in json.dumps(job,ensure_ascii=False)
        assert job['payload']['error']['type']=='ValidationError'
        assert job['payload']['error']['validation_types']=={'int_parsing':1}


def test_legacy_failed_job_is_filtered_in_detail_and_status_without_rewriting_store(tmp_path):
    settings=replace(Settings(),database=tmp_path/'db');app=create_app(settings)
    with TestClient(app) as client:
        store=app.state.store;job_id=store.job_create('synthetic_test')
        store.job_update(job_id,'failed',0,'old validation input_value='+SECRET,
            {'error':{'type':'ValidationError','message':SECRET,'validation_types':{'int_parsing':1,SECRET:1}},'raw_input':SECRET})
        original=store.job(job_id)
        detail=client.get('/api/jobs/'+job_id).json()
        status=client.get('/api/status').json()
        assert SECRET not in json.dumps(detail,ensure_ascii=False)
        assert SECRET not in json.dumps(status,ensure_ascii=False)
        assert detail['payload']=={'error':{'type':'ValidationError','validation_types':{'int_parsing':1}}}
        assert store.job(job_id)==original


def test_successful_job_payload_remains_available():
    original={'status':'completed','message':'处理完成','payload':{'synthetic_result':SECRET}}
    assert public_job(original)==original


@pytest.mark.parametrize('name',[[],{'untrusted':SECRET}])
def test_malformed_legacy_error_type_is_not_echoed_or_crashed(name):
    result=public_job({'status':'failed','message':SECRET,'payload':{'error':{'type':name}}})
    assert result['payload']['error']['type']=='Exception'
    assert SECRET not in json.dumps(result)


def test_database_error_code_remains_visible_without_exception_value():
    error=pymysql.OperationalError(1045,SECRET)
    result=public_job({'status':'failed','message':safe_error(error),
        'payload':{'error':{'type':'OperationalError','database_error_code':1045}}})
    assert '1045' in result['message'] and SECRET not in json.dumps(result)
