import asyncio
import base64
from dataclasses import replace
import hashlib
import json
import os
import stat
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from clinical_matcher.app import create_app
from clinical_matcher.config import Settings
from clinical_matcher.provider_audit import PrivateProviderAudit,AuditStorageError,current_provider_job
from clinical_matcher.providers import Providers,ProviderError


class Usage:
    def __init__(self):self.calls=[]
    def usage(self,*args):self.calls.append(args)


def records(root):return [json.loads(path.read_text()) for path in root.glob('CALL_*.json')]


def settings(tmp_path,**kwargs):
    return replace(Settings(),llm_base='https://model.invalid',llm_min_interval=0,
                   provider_audit_dir=tmp_path/'audit',**kwargs)


async def test_exact_sent_body_and_invalid_model_json_are_retained_privately(tmp_path):
    sent=[]
    response=httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'INVALID_JSON_SYNTHETIC'}}]})
    def handler(request):sent.append(request.content);return response
    cfg=settings(tmp_path);provider=Providers(cfg,Usage(),httpx.MockTransport(handler))
    with pytest.raises(ProviderError,match='JSON 无法解析'):await provider.chat('synthetic system','合成输入')
    saved=records(cfg.provider_audit_dir);assert len(saved)==1
    record=saved[0]
    assert base64.b64decode(record['request']['body_base64'])==sent[0]
    assert record['request']['original_sha256']==hashlib.sha256(sent[0]).hexdigest()
    assert base64.b64decode(record['response']['body_base64'])==response.content
    assert record['state']=='HTTP_RECEIVED' and record['semantic_validation']=='NOT_ASSERTED'
    assert not record['model_weight_revision_verified']
    assert stat.S_IMODE(cfg.provider_audit_dir.stat().st_mode)==0o700
    assert all(stat.S_IMODE(path.stat().st_mode)==0o600 for path in cfg.provider_audit_dir.iterdir())


async def test_disabled_capture_has_no_side_effect_and_does_not_change_index_fingerprint(tmp_path):
    cfg=settings(tmp_path);disabled=replace(cfg,provider_audit_dir=None,provider_audit_run_id='other')
    assert cfg.fingerprint()==disabled.fingerprint()
    assert cfg.public()['provider_audit_enabled'] and not disabled.public()['provider_audit_enabled']
    provider=Providers(disabled,Usage(),httpx.MockTransport(lambda request:httpx.Response(200,json={'value':1})))
    assert await provider.post('extract',cfg.llm_base,'','model','chat/completions',{})=={'value':1}
    assert not cfg.provider_audit_dir.exists()


async def test_each_retry_keeps_a_distinct_attempt_and_one_logical_call(tmp_path):
    count=0
    def handler(request):
        nonlocal count
        count+=1
        return httpx.Response(503,text='synthetic temporary failure',headers={'Retry-After':'0'}) if count==1 else httpx.Response(200,json={'value':1})
    cfg=settings(tmp_path);usage=Usage();provider=Providers(cfg,usage,httpx.MockTransport(handler))
    assert await provider.post('extract',cfg.llm_base,'','model','chat/completions',{})=={'value':1}
    saved=sorted(records(cfg.provider_audit_dir),key=lambda row:row['metadata']['attempt'])
    assert [row['response']['status_code'] for row in saved]==[503,200]
    assert [row['metadata']['attempt'] for row in saved]==[1,2]
    assert len({row['metadata']['logical_call_id'] for row in saved})==1
    assert len(usage.calls)==1


async def test_http_error_body_redacts_known_keys_without_logging_authorization(tmp_path):
    secret='SYNTHETIC_API_KEY_NEVER_LOG'
    response=httpx.Response(401,text='bad credential '+secret)
    def handler(request):
        assert request.headers['Authorization']=='Bearer '+secret
        return response
    cfg=settings(tmp_path,llm_key=secret);provider=Providers(cfg,Usage(),httpx.MockTransport(handler))
    with pytest.raises(ProviderError,match='HTTP 401'):await provider.chat('system','synthetic input')
    saved=records(cfg.provider_audit_dir)[0];stored=base64.b64decode(saved['response']['body_base64'])
    assert secret.encode() not in stored and b'[redacted]' in stored
    assert saved['response']['original_sha256']==hashlib.sha256(response.content).hexdigest()
    assert saved['response']['stored_sha256']==hashlib.sha256(stored).hexdigest()
    assert not saved['response']['original_bytes_fully_retained']
    assert 'Authorization' not in json.dumps(saved)


@pytest.mark.parametrize('unsafe',['public_permissions','symlink'])
async def test_unapproved_audit_directory_rejects_before_http_call(tmp_path,unsafe):
    cfg=settings(tmp_path);target=tmp_path/'target';target.mkdir(mode=0o700)
    if unsafe=='symlink':cfg.provider_audit_dir.symlink_to(target,target_is_directory=True)
    else:cfg.provider_audit_dir.mkdir();cfg.provider_audit_dir.chmod(0o755)
    calls=[]
    provider=Providers(cfg,Usage(),httpx.MockTransport(lambda request:calls.append(request)))
    with pytest.raises(ProviderError,match='审计保存失败'):await provider.chat('system','input')
    assert not calls and not list(target.iterdir())


async def test_response_audit_failure_does_not_return_a_successful_model_result(tmp_path,monkeypatch):
    original=PrivateProviderAudit.save
    def save(audit):
        if audit.record['state']=='HTTP_RECEIVED':raise AuditStorageError('synthetic storage fault')
        original(audit)
    monkeypatch.setattr(PrivateProviderAudit,'save',save)
    cfg=settings(tmp_path);provider=Providers(cfg,Usage(),httpx.MockTransport(lambda request:httpx.Response(200,json={'value':1})))
    with pytest.raises(ProviderError,match='审计保存失败'):
        await provider.post('extract',cfg.llm_base,'','model','chat/completions',{})
    assert records(cfg.provider_audit_dir)[0]['state']=='STARTED'


async def test_cancellation_keeps_a_cancelled_attempt_and_propagates(tmp_path):
    async def handler(request):raise asyncio.CancelledError()
    cfg=settings(tmp_path);provider=Providers(cfg,Usage(),httpx.MockTransport(handler))
    with pytest.raises(asyncio.CancelledError):await provider.post('extract',cfg.llm_base,'','model','chat/completions',{})
    saved=records(cfg.provider_audit_dir)
    assert len(saved)==1 and saved[0]['state']=='CANCELLED'


async def test_transport_timeouts_keep_all_attempts_without_exception_text(tmp_path,monkeypatch):
    async def no_sleep(*args):pass
    monkeypatch.setattr('clinical_matcher.providers.asyncio.sleep',no_sleep)
    def handler(request):raise httpx.ReadTimeout('SYNTHETIC_UNTRUSTED_ERROR_TEXT')
    cfg=settings(tmp_path);provider=Providers(cfg,Usage(),httpx.MockTransport(handler))
    with pytest.raises(ProviderError,match='超时或连接失败'):
        await provider.post('extract',cfg.llm_base,'','model','chat/completions',{})
    saved=records(cfg.provider_audit_dir)
    assert len(saved)==3 and all(row['state']=='TRANSPORT_ERROR' for row in saved)
    assert all(row['transport_error_type']=='ReadTimeout' for row in saved)
    assert 'SYNTHETIC_UNTRUSTED_ERROR_TEXT' not in json.dumps(saved)


async def test_parallel_job_contexts_do_not_cross_bind_patient_inputs(tmp_path):
    cfg=settings(tmp_path)
    async def handler(request):
        await asyncio.sleep(0)
        return httpx.Response(200,json={'value':1})
    provider=Providers(cfg,Usage(),httpx.MockTransport(handler))
    async def call(job):
        token=current_provider_job.set(job)
        try:await provider.post('extract',cfg.llm_base,'','model','chat/completions',{'synthetic_job':job})
        finally:current_provider_job.reset(token)
    await asyncio.gather(call('J1'),call('J2'))
    for record in records(cfg.provider_audit_dir):
        body=json.loads(base64.b64decode(record['request']['body_base64']))
        assert body['synthetic_job']==record['metadata']['job_id']
    assert current_provider_job.get() is None


def test_private_modes_and_endpoint_redaction_under_permissive_umask(tmp_path):
    root=tmp_path/'audit';request=httpx.Request('POST','https://user:pass@model.invalid/v1?token=secret#fragment',json={'synthetic':True})
    previous=os.umask(0)
    try:
        audit=PrivateProviderAudit(root,{'role':'extract'},request)
        audit.received(httpx.Response(200,json={}))
    finally:os.umask(previous)
    record=records(root)[0]
    assert record['metadata']['endpoint']=='https://model.invalid/v1'
    assert stat.S_IMODE(root.stat().st_mode)==0o700 and stat.S_IMODE(audit.path.stat().st_mode)==0o600
    assert not list(root.glob('*.tmp'))


def test_api_background_job_links_the_actual_call_to_its_job_id(tmp_path,monkeypatch):
    import clinical_matcher.experience_recall as module
    cfg=settings(tmp_path);provider=Providers(cfg,Usage(),httpx.MockTransport(lambda request:httpx.Response(200,json={
        'choices':[{'finish_reason':'stop','message':{'content':'{"synthetic":true}'}}]})))
    async def work(settings,store,providers,request,progress):return (await providers.chat('system','synthetic'))[0]
    monkeypatch.setattr(module,'recall',work)
    with TestClient(create_app(cfg,providers=provider)) as client:
        response=client.post('/api/experience-recall',json={'query_patient_id':'SYNTHETIC_QUERY',
            'anchor_time':'2026-01-02T00:00:00+08:00','documents':[{'document_id':'D1',
            'document_time':'2026-01-01T00:00:00+08:00','available_at':'2026-01-01T00:00:00+08:00',
            'availability_basis':'synthetic','text':'合成记录'}]})
        assert response.status_code==202;job=response.json()['job_id']
        for _ in range(100):
            result=client.get('/api/jobs/'+job).json()
            if result['status']=='completed':break
            time.sleep(.02)
        assert result['status']=='completed'
    assert records(cfg.provider_audit_dir)[0]['metadata']['job_id']==job
