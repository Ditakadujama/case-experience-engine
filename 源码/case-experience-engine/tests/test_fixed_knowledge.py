import json
import httpx
import pytest

from case_experience.config import Settings
from case_experience.fixed_knowledge import FixedKnowledgeClient
from case_experience.demo import sample_request,DemoModels
from case_experience.models import AnswerRequest
from case_experience.engine import Engine


class Trace:
    def __init__(self):self.files={}
    def save(self,name,value):self.files[name]=value


async def retrieve(response,max_chars=10000):
    trace=Trace()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:response)) as client:
        result=await FixedKnowledgeClient(Settings(fixed_knowledge_url='http://evidence.test'),client).retrieve('证据测试',trace,max_chars)
    return result,trace


async def test_real_contract_retains_response_and_does_not_invent_source_version():
    body={'count':1,'evidence':[{'content':'原文证据','source_title':'来源甲'}]}
    result,trace=await retrieve(httpx.Response(200,json=body))
    assert result['status']=='AVAILABLE' and '原文证据' in result['knowledge'][0]
    assert result['sources'][0]['source_version'] is None
    assert result['five_layer_trace_complete'] is False
    assert trace.files['13_fixed_hits']==body
    assert trace.files['13_fixed_rag_query']=={'question':'证据测试'}


@pytest.mark.parametrize('body',[
    {'count':2,'evidence':[{'content':'证据'}]},
    {'count':True,'evidence':[{'content':'证据'}]},
    {'count':1,'evidence':[{'content':12}]},
    [],
])
async def test_invalid_contract_is_explicit_failure(body):
    result,_=await retrieve(httpx.Response(200,json=body))
    assert result['status']=='UNAVAILABLE' and result['knowledge']==[]


async def test_empty_is_distinct_from_failure():
    empty,_=await retrieve(httpx.Response(200,json={'count':0,'evidence':[]}))
    failure,_=await retrieve(httpx.Response(503))
    assert empty['status']=='EMPTY'
    assert failure['status']=='UNAVAILABLE'


async def test_budget_preserves_complete_originals_and_records_omissions():
    result,trace=await retrieve(httpx.Response(200,json={'count':2,'evidence':[
        {'content':'完整原文'*500},{'content':'短证据'}]}),max_chars=100)
    assert len(result['knowledge'])==1 and '短证据' in result['knowledge'][0]
    assert result['omissions']==[{'index':0,'reason':'input_budget'}]
    assert len(trace.files['13_fixed_hits']['evidence'])==2


@pytest.mark.parametrize('available',[True,False])
async def test_answer_receives_actual_fixed_evidence_or_failure_status(tmp_path,available):
    calls=[]
    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200,json={'count':1,'evidence':[{'content':'固定证据','source_title':'文献'}]}) if available else httpx.Response(503)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        engine=Engine(Settings(mode='demo',runs_dir=tmp_path),None,None,DemoModels())
        engine.fixed_retriever=FixedKnowledgeClient(Settings(fixed_knowledge_url='http://evidence.test'),client)
        req=AnswerRequest(**{**sample_request().model_dump(),'fixed_knowledge':[]},use_case=False)
        result=await engine.answer(req)
    assert result['status']=='READY'
    assert len(calls)==1
    original=json.loads((tmp_path/result['trace_id']/'00_original_question.json').read_text())
    question=json.loads((tmp_path/result['trace_id']/'00_question.json').read_text())
    assert original==req.model_dump(mode='json')
    assert question['use_case'] is False and question['doctor_question']==req.doctor_question
    assert original['fixed_knowledge']==[]
    payload=json.loads((tmp_path/result['trace_id']/'10_final_input.json').read_text())
    assert payload['FIXED_KNOWLEDGE_STATUS']==('AVAILABLE' if available else 'UNAVAILABLE')
    assert bool(payload['FIXED_KNOWLEDGE'])==available
    assert 'CASE_EXPERIENCE' not in payload


async def test_timeout_is_explicit_and_has_no_fake_evidence():
    def timeout(req):raise httpx.ReadTimeout('test')
    trace=Trace()
    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
        result=await FixedKnowledgeClient(Settings(fixed_knowledge_url='http://evidence.test'),client).retrieve('测试',trace,1000)
    assert result['status']=='UNAVAILABLE' and result['knowledge']==[]
    assert result['error_type']=='ReadTimeout'


@pytest.mark.parametrize('count',[0,1])
async def test_comparison_freezes_one_knowledge_snapshot_for_both_routes(tmp_path,count):
    from case_experience.app import create_app
    from case_experience.cross_check import CrossCheckRequest,cross_check
    calls=[]
    def handler(req):
        calls.append(req)
        return httpx.Response(200,json={'count':count,'evidence':[{'content':'同一固定证据'}] if count else []})
    app=create_app(Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs',timeout_ms=10000))
    async with app.router.lifespan_context(app),httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        engine=app.state.engine
        engine.fixed_retriever=FixedKnowledgeClient(Settings(fixed_knowledge_url='http://evidence.test'),client)
        req=CrossCheckRequest(**{**sample_request().model_dump(),'fixed_knowledge':[]})
        result=await cross_check(engine,req)
    assert len(calls)==1
    assert result['direct']['status']==result['enhanced']['status']=='READY'
    payloads=[json.loads((tmp_path/'runs'/result[route]['trace_id']/'10_final_input.json').read_text()) for route in ['direct','enhanced']]
    assert payloads[0]['FIXED_KNOWLEDGE']==payloads[1]['FIXED_KNOWLEDGE']
    assert bool(payloads[0]['FIXED_KNOWLEDGE'])==bool(count)
    assert 'CASE_EXPERIENCE' not in payloads[0] and 'CASE_EXPERIENCE' in payloads[1]
