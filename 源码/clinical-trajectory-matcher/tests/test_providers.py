from dataclasses import replace
import httpx
import pytest
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.providers import Providers, ProviderError, score_values, normalize_vector


def test_rerank_indices_and_raw_scale():
    assert score_values([{'index':1,'score':1.1},{'index':0,'score':.9}],2)==[.9,1.1]
    for value in ([{'index':0,'score':1},{'index':0,'score':2}],[float('nan')],[1,2]):
        with pytest.raises(ProviderError):score_values(value,1 if len(value)==1 else 2 if isinstance(value[0],dict) else 3)


@pytest.mark.parametrize('value',[[0,0],[float('inf'),1],[[1,2]],None])
def test_invalid_vectors_rejected(value):
    with pytest.raises(ProviderError):normalize_vector(value)


async def test_embedding_uses_returned_indices_and_cache(tmp_path):
    calls=[]
    def handler(request):
        import json
        payload=json.loads(request.content);calls.append(payload)
        return httpx.Response(200,json={'data':[{'index':1,'embedding':[0,2]},{'index':0,'embedding':[3,0]}]})
    s=replace(Settings(),embedding_base='https://test.invalid');p=Providers(s,Store(tmp_path/'db'),httpx.MockTransport(handler))
    assert await p.embed(['A','B'],query=True)==[[1,0],[0,1]]
    assert await p.embed(['A','B'],query=True)==[[1,0],[0,1]]
    assert len(calls)==1 and calls[0]['input'][0].startswith('Instruct:')


async def test_truncated_json_is_never_accepted(tmp_path):
    def handler(request):return httpx.Response(200,json={'choices':[{'finish_reason':'length','message':{'content':'{"facts":[]}'}}]})
    p=Providers(replace(Settings(),llm_base='https://test.invalid'),Store(tmp_path/'db'),httpx.MockTransport(handler))
    with pytest.raises(ProviderError,match='截断'):await p.chat('test','test')


async def test_campus_access_error_is_actionable_without_leaking_response(tmp_path):
    def handler(request):return httpx.Response(420,text='<html>请通过校园网/VPN访问 visitor-private-address</html>')
    p=Providers(replace(Settings(),embedding_base='https://test.invalid'),Store(tmp_path/'db'),httpx.MockTransport(handler))
    with pytest.raises(ProviderError,match='校园网/VPN') as error:
        await p.embed(['连接测试'])
    assert 'visitor-private-address' not in str(error.value)
    assert '420' in str(error.value)
