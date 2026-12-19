from dataclasses import replace
import asyncio
import pytest
from clinical_matcher.config import Settings
from clinical_matcher.ranking import representative_documents, shortlist, rerank_candidates


def recalled(cid,rank,concept=0,vector=False):
    channels={'keyword':{'rank':rank,'score':1}}
    if concept:channels['concept']={'rank':1,'score':concept}
    if vector:channels['vector']={'rank':1,'score':1}
    return {'case_id':cid,'fusion_score':1/rank,'vector_score':1,'channels':channels}


def test_shortlist_preserves_vector_and_rare_problem_routes(make_fact):
    rows=[recalled(str(i),i+1) for i in range(20)]
    rows[-1]=recalled('19',20,vector=True)
    rows[-2]=recalled('18',19,concept=1)
    cases={str(i):{'facts':[make_fact(concept='少见问题' if i==18 else '常见问题')]} for i in range(20)}
    picked=shortlist(rows,cases,['少见问题'],3)
    assert {x['case_id'] for x in picked}=={'0','18','19'}


def test_representatives_keep_endpoints_and_critical_event(make_fact):
    facts=[make_fact(i,state='stable') for i in range(30)]
    critical=make_fact(15,concept='气管插管',kind='treatment',critical=True,state='started')
    facts.extend([critical,make_fact(4,role='planned',critical=True,quote='拟进行治疗，尚未实施。')])
    selected=representative_documents(facts,'下肢无力',4)
    ids={x['fact_id'] for x in selected}
    assert {facts[0].id,facts[29].id,critical.id}<=ids
    assert facts[-1].id not in ids and len(selected)<=4
    assert all(x['text'] in {f.text() for f in facts} for x in selected)


def test_requested_lab_and_treatment_kinds_reach_rerank_samples(make_fact):
    lab=make_fact(0,concept='射血分数降低',kind='lab',quote='EF约35%')
    treatment=make_fact(0,concept='机械通气',kind='treatment',quote='经口气管插管接呼吸机辅助通气')
    # Without the requested condition the kind filter drops both, which is the defect.
    assert representative_documents([lab],'射血分数降低',2)==[]
    assert representative_documents([treatment],'机械通气',2)==[]
    extra={'射血分数降低','机械通气'}
    assert [d['text'] for d in representative_documents([lab],'射血分数降低',2,extra)]==[lab.text()]
    assert [d['text'] for d in representative_documents([treatment],'机械通气',2,extra)]==[treatment.text()]


async def test_rerank_evidence_records_requested_lab_and_treatment_query_fragments(make_fact):
    class Provider:
        async def rerank(self,query,docs): return [1.0]*len(docs)
    s=replace(Settings(),rerank_candidates=4,rerank_query_documents=2,rerank_case_documents=3)
    query=[make_fact(0,concept='射血分数降低',kind='lab',quote='EF约35%'),
           make_fact(0,concept='机械通气',kind='treatment',quote='经口气管插管接呼吸机辅助通气')]
    cases={'a':{'facts':query}}
    rows=[recalled('a',1)]
    extra={'射血分数降低','机械通气'}
    results,audit=await rerank_candidates(Provider(),s,query,cases,['射血分数降低','机械通气'],rows,
                                          extra_concepts=extra)
    evidence=results[0]['rerank_evidence']
    assert evidence['射血分数降低']['query'] and evidence['机械通气']['query']
    assert audit['document_pairs']>0
    bare,_=await rerank_candidates(Provider(),s,query,cases,['射血分数降低','机械通气'],rows)
    assert bare[0]['rerank_evidence']['射血分数降低']['query']==[]
    assert bare[0]['rerank_evidence']['机械通气']['query']==[]


async def test_reranking_is_bounded_and_records_original_evidence(make_fact):
    class Provider:
        def __init__(self):self.calls=0;self.active=0;self.peak=0;self.pairs=0
        async def rerank(self,query,docs):
            self.calls+=1;self.pairs+=len(docs);self.active+=1;self.peak=max(self.peak,self.active)
            await asyncio.sleep(.001);self.active-=1
            return [float('证据标记' in d) for d in docs]
    p=Provider();s=replace(Settings(),rerank_candidates=8,rerank_query_documents=2,rerank_case_documents=4,concurrency=2)
    q=[make_fact(i) for i in range(80)]
    cases={str(i):{'facts':[make_fact(day,quote=f'证据标记 {i} {day}') for day in range(40)]} for i in range(50)}
    candidates=[recalled(cid,int(cid)+1,concept=1) for cid in cases]
    results,audit=await rerank_candidates(p,s,q,cases,['下肢无力'],candidates)
    assert len(results)==8 and audit['recalled_cases']==50
    assert p.calls==audit['planned_batches']<=2 and p.pairs<=8*4*2 and p.peak<=2
    assert all(r['rerank_score']==1 for r in results)
    for result in results:
        evidence=result['rerank_evidence']['下肢无力']
        assert len(evidence['query'])<=2 and len(evidence['candidate'])<=4
        assert {d['fact_id'] for d in evidence['candidate']}<={f.id for f in cases[result['case_id']]['facts']}


async def test_rerank_failure_waits_for_inflight_wave(make_fact):
    class Provider:
        def __init__(self):self.finished=False;self.calls=0
        async def rerank(self,query,docs):
            self.calls+=1
            if self.calls==1:raise RuntimeError('failed request')
            await asyncio.sleep(.01);self.finished=True
            return [1]*len(docs)
    p=Provider();s=replace(Settings(),rerank_candidates=10,rerank_case_documents=4)
    cases={str(i):{'facts':[make_fact(j) for j in range(4)]} for i in range(10)}
    with pytest.raises(RuntimeError,match='failed request'):
        await rerank_candidates(p,s,[make_fact()],cases,['下肢无力'],[recalled(cid,int(cid)+1) for cid in cases])
    assert p.finished


def test_search_budget_changes_result_version_without_rebuilding_index():
    before=Settings();after=replace(before,rerank_candidates=12)
    assert before.fingerprint()==after.fingerprint()
    assert before.public()['index_configuration']==after.public()['index_configuration']
    assert before.public()['configuration']!=after.public()['configuration']
