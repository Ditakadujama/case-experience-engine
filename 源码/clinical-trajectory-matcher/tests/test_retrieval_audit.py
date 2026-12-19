from types import SimpleNamespace

from clinical_matcher.config import Settings
from clinical_matcher.retrieval import HybridRetriever


async def test_retrieval_audit_keeps_unrounded_scores_and_clears_on_empty_query(make_fact,monkeypatch):
    class Providers:
        async def embed(self,texts,query=False):
            assert query
            return [[1.0,0.0]]

    class Index:
        def search(self,*args,**kwargs):
            return [SimpleNamespace(payload={'case_id':cid},score=score)
                    for cid,score in [('a',.123456789),('b',.123456781)]]

    query=make_fact()
    cases={cid:{'facts':[make_fact(quote=cid)]} for cid in ['a','b']}
    retriever=HybridRetriever(Providers(),Settings(),30)
    retriever.index=Index()
    monkeypatch.setattr(retriever,'lexical_scores',lambda *args: (
        {'a':.333333333,'b':.333333332},{'a':1.0,'b':0.0}))
    result=await retriever.retrieve([query],cases,[query.concept])
    assert [item['case_id'] for item in result]==['a','b']
    channels=retriever.last_audit['channels']
    assert [item['raw_score'] for item in channels['vector']]==[.123456789,.123456781]
    assert [item['raw_score'] for item in channels['keyword']]==[.333333333,.333333332]
    assert [item['case_id'] for item in channels['concept']]==['a']
    assert [item['score'] for item in retriever.last_audit['fusion']]==[item['fusion_score'] for item in result]
    assert await retriever.retrieve([],cases,[])==[]
    assert retriever.last_audit['status']=='EMPTY'
    assert retriever.last_audit['channels']=={} and retriever.last_audit['fusion']==[]
