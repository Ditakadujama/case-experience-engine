from dataclasses import replace
from datetime import date, datetime, timedelta
import json
import pytest
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.ingest import normalize_row
from clinical_matcher.models import ExtractedRecord, Evidence, SearchRequest, FeedbackRequest, digest
from clinical_matcher.engine import Engine
from clinical_matcher.evaluation import metrics


class OptimisticProvider:
    """Intentionally endorses every pair, to test that program gates override the model."""
    def __init__(self):self.calls=[]
    async def embed(self,texts,query=False):return [[1.,0.] for _ in texts]
    async def rerank(self,query,documents):self.calls.append('rerank');return [1.]*len(documents)
    async def chat(self,system,prompt,role='extract'):
        self.calls.append(role);data=json.loads(prompt)
        if role=='normalize':return {'equivalences':[]},'test-double'
        assert role=='verify'
        q=[x['id'] for x in data['query_facts']];c=[x['id'] for x in data['candidate_facts']]
        return {'decision':'supported','summary':'测试替身总是支持','matches':[{'query_fact_ids':q,'candidate_fact_ids':c,'reason':'测试替身'}] if q and c else [],'conflicts':[],'gaps':[]},'test-double'


def put_case(store,s,make_fact,name,states,side='left',source='archive',patient=None):
    for i,state in enumerate(states):
        day=date(2026,1,1)+timedelta(days=i)
        side_text={'left':'左','right':'右'}.get(side,'')
        text=f'{name}记录：第{i+1}天{side_text}下肢无力，{state}。'
        row=normalize_row({'id':name+str(i),'patient_id':patient or name,'archive_date':str(day),'rounds_record':text,'progress_record':text},source)
        f=make_fact(i,state=state,laterality=side,quote=text)
        f=f.model_copy(update={'record_key':row.record_key,'raw_site':side_text+'下肢','evidence':Evidence(record_key=row.record_key,field='progress_record',quote=text,start=0,end=len(text),content_hash=row.content_hash)})
        store.import_rows([row]);store.save_extract(row,ExtractedRecord(record_key=row.record_key,configuration=s.fingerprint(),facts=[f]))
    return row.case_key


@pytest.fixture
def setup_engine(tmp_path):
    s=replace(Settings(),database=tmp_path/'db');st=Store(s.database);p=OptimisticProvider()
    return s,st,p,Engine(s,st,p)


async def test_positive_strict_and_conflict_override(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'query',['stable','worsening','improving'])
    good=put_case(st,s,make_fact,'good',['stable','worsening','improving'])
    bad=put_case(st,s,make_fact,'side',['stable','worsening','improving'],side='right')
    r=await e.search(SearchRequest(case_id=q,cutoff='2026-01-03'))
    assert next(c for c in r['candidates'] if c['case_id']==good)['group']=='strict'
    assert next(c for c in r['candidates'] if c['case_id']==bad)['group']!='strict'
    assert r['candidates'][0]['case_id']==good


async def test_common_problem_with_unknown_course_is_partial_not_strict(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'q',['unknown','unknown'])
    good=put_case(st,s,make_fact,'c',['unknown','unknown'])
    side=put_case(st,s,make_fact,'side',['unknown','unknown'],side='right')
    r=await e.search(SearchRequest(case_id=q,cutoff='2026-01-02'))
    c=next(x for x in r['candidates'] if x['case_id']==good)
    assert c['problem_comparison']['coverage']==1 and c['alignment']['coverage']==0
    assert c['group']=='partial' and c['alignment']['pace']['ratio'] is None
    assert next(x for x in r['candidates'] if x['case_id']==side)['group']=='insufficient'
    assert r['rerank_audit']['reranked_cases']==2
    score_rows=r['rerank_audit']['score_rows']
    assert {row['case_id'] for row in score_rows}=={good,side}
    assert [row['rank'] for row in score_rows]==[1,2]
    assert {row['case_id']:row['score'] for row in score_rows}=={
        row['case_id']:row['rerank_score'] for row in r['candidates']
    }


async def test_common_problem_with_opposing_course_retains_conflict(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'q',['worsening','critical'])
    cid=put_case(st,s,make_fact,'c',['improving','resolved'])
    r=await e.search(SearchRequest(case_id=q,cutoff='2026-01-02'))
    c=next(x for x in r['candidates'] if x['case_id']==cid)
    assert c['problem_comparison']['coverage']==1 and c['group']!='strict'
    assert c['conflicts'] and c['alignment']['coverage']==0
    assert len(c['facts'])==2 and len(c['records'])==2


async def test_cutoff_self_and_synthetic_isolation(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'query',['stable','improving','critical'])
    good=put_case(st,s,make_fact,'good',['stable','improving'])
    put_case(st,s,make_fact,'samepatient',['stable','improving'],patient='query')
    put_case(st,s,make_fact,'synthetic',['stable','improving'],source='synthetic')
    r=await e.search(SearchRequest(case_id=q,cutoff='2026-01-02'))
    assert {c['case_id'] for c in r['candidates']}=={good}
    assert all(f['archive_date']<='2026-01-02' and f['state']!='critical' for f in r['query_facts'])


async def test_ablation_strategies_are_distinct(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'query',['stable','worsening','improving'])
    put_case(st,s,make_fact,'reverse',['improving','worsening','stable'])
    request=SearchRequest(case_id=q,cutoff='2026-01-03',strategy='relations')
    relation_result=await e.search(request)
    trajectory_result=await e.search(request.model_copy(update={'strategy':'trajectory'}))
    assert 'rerank' not in p.calls and 'verify' not in p.calls
    assert relation_result['candidates'][0]['alignment']['coverage']==1
    assert trajectory_result['candidates'][0]['alignment']['coverage']<1
    assert relation_result['candidates'][0]['group']!='strict'


async def test_no_candidate_is_a_valid_empty_result(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'query',['stable','improving'])
    r=await e.search(SearchRequest(case_id=q,cutoff='2026-01-02'))
    assert r['candidates']==[] and r['eligible_cases']==0 and st.result(r['id'])


async def test_build_checks_index_before_paid_model_calls(setup_engine,make_fact,monkeypatch):
    s,st,p,e=setup_engine
    cid=put_case(st,s,make_fact,'query',['stable'])
    def locked(settings):raise ValueError('本机 Qdrant 正被其他进程使用')
    monkeypatch.setattr('clinical_matcher.engine.QdrantIndex',locked)
    calls=[]
    async def extract(row):calls.append('extract');raise AssertionError('must not extract')
    async def embed(texts,query=False):calls.append('embed');raise AssertionError('must not embed')
    e.extractor.extract=extract;p.embed=embed
    with pytest.raises(ValueError,match='其他进程'):
        await e.build([cid])
    assert calls==[]


async def test_input_snapshot_is_captured_before_model_calls(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'query',['stable','improving'])
    put_case(st,s,make_fact,'candidate',['stable','improving'])
    versions={r.record_key:r.content_hash for r in st.rows(q)}
    original_embed=p.embed
    async def update_during_search(texts,query=False):
        put_case(st,s,make_fact,'query',['critical','resolved'])
        return await original_embed(texts,query)
    p.embed=update_during_search
    r=await e.search(SearchRequest(case_id=q,cutoff='2026-01-02'))
    assert {x['record_key']:x['content_hash'] for x in r['query_records']}==versions
    assert {x.record_key:x.content_hash for x in st.rows(q)}!=versions
    snapshot=st.result_query(r)
    assert [f['state'] for row in snapshot['records'] for f in row['facts']]==['stable','improving']
    assert 'stable' in snapshot['records'][0]['fields']['progress_record']


async def test_duplicate_content_is_excluded_even_if_not_built(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'query-long-name'*25,['stable','improving'])
    for row in st.rows(q):
        st.import_rows([row.model_copy(update={'id':'duplicate-'+row.id,'patient_id':'copied','content_hash':digest(['copied',row.content_hash])})])
    r=await e.search(SearchRequest(case_id=q,cutoff='2026-01-02'))
    assert r['candidates']==[] and r['unindexed_cases']==0


async def test_empty_observation_day_blocks_strict_status(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'q',['stable','worsening','improving'])
    c=put_case(st,s,make_fact,'c',['stable','worsening','improving'])
    row=st.rows(c)[1]
    st.save_extract(row,ExtractedRecord(record_key=row.record_key,configuration=s.fingerprint(),facts=[]))
    r=await e.search(SearchRequest(case_id=q,cutoff='2026-01-03'))
    assert r['candidates'][0]['group']!='strict' and any('没有可用临床事实' in g for g in r['candidates'][0]['gaps'])


async def test_feedback_denominators_and_version_groups(setup_engine,make_fact):
    s,st,p,e=setup_engine
    q=put_case(st,s,make_fact,'query',['stable','improving'])
    good=put_case(st,s,make_fact,'good',['stable','improving'])
    bad=put_case(st,s,make_fact,'bad',['stable','improving'],side='right')
    r=await e.search(SearchRequest(case_id=q,cutoff='2026-01-02'))
    assert metrics(st)['strategies'][0]['acceptance'] is None
    st.feedback(FeedbackRequest(result_id=r['id'],candidate_id=good,verdict='acceptable'))
    st.feedback(FeedbackRequest(result_id=r['id'],candidate_id=bad,verdict='uncertain'))
    m=metrics(st)['strategies'][0]
    assert m['acceptance']==1 and m['acceptance_denominator']==1 and m['uncertain']==1
    assert m['fully_reviewed_queries']==1 and m['query_acceptance']==1
    with pytest.raises(ValueError):st.feedback(FeedbackRequest(result_id=r['id'],verdict='none_acceptable'))
    with pytest.raises(ValueError):st.feedback(FeedbackRequest(result_id=r['id'],candidate_id='missing',verdict='unacceptable'))
    # History pagination must not silently cap evaluation at 100 saved queries.
    for _ in range(101):st.save_result({**r,'candidates':[]})
    assert metrics(st)['strategies'][0]['queries']==102
