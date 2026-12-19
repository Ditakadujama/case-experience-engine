from datetime import datetime
import pytest
from clinical_matcher.config import Settings
from clinical_matcher.models import ExperienceRecallRequest, ExtractedRecord
from clinical_matcher import experience_recall as module


def request(**updates):
    return ExperienceRecallRequest.model_validate({'query_patient_id':'CURRENT',
        'anchor_time':'2026-01-02T23:59:00+08:00','excluded_patient_ids':['COHORT'],
        'documents':[{'document_id':'DOC','document_time':'2026-01-01T10:00:00+08:00',
                      'available_at':'2026-01-01T10:00:00+08:00','text':'下肢无力'}],**updates})


def test_external_query_rejects_future_availability_and_unknown_fields():
    doc=request().documents[0].model_dump(mode='json')
    with pytest.raises(ValueError,match='截止'):
        request(documents=[{**doc,'available_at':'2026-01-03T00:00:00+08:00'}])
    with pytest.raises(ValueError):request(hidden_outcome='真实结局')


@pytest.mark.parametrize('missing_window',[False,True])
async def test_external_query_is_not_indexed_and_rerank_uses_window_only(monkeypatch,make_fact,missing_window):
    query=make_fact(0);past=make_fact(0);later=make_fact(8,quote='未来结局标记')
    calls=[]
    async def extract(self,row):
        assert isinstance(self.store,module.TransientExtracts)
        assert row.source=='external_query' and row.archive_date.isoformat()=='2026-01-01'
        self.store.save_extract(row,None)
        return ExtractedRecord(record_key=row.record_key,configuration='test',facts=[query])
    def load_cases(self):
        return {cid:{'patient_id':pid,'input_kind':'summary_day','facts':[past,later],
                     'records':[],'warnings':[]} for cid,pid in [('a','HISTORY'),('b','CURRENT'),('c','COHORT')]}
    async def retrieve(self,facts,cases,focus,**kwargs):
        assert set(cases)=={'a'}
        self.last_audit={'channels':{'vector':[{'case_id':'a','rank':1,'raw_score':.123456789}]}}
        return [{'case_id':'a','fusion_score':1,'channels':{}}]
    async def rerank(p,s,facts,cases,focus,recalled,*args,**kwargs):
        assert [f.id for f in cases['a']['facts']]==[past.id]
        calls.append('window_rerank')
        return [{**recalled[0],'rerank_score':.8}],{}
    def snapshot(store,candidate):return {'record_id':'1'}
    monkeypatch.setattr(module.Extractor,'extract',extract)
    monkeypatch.setattr(module.Engine,'load_recall_cases',load_cases)
    monkeypatch.setattr(module.HybridRetriever,'retrieve',retrieve)
    monkeypatch.setattr(module,'rerank_candidates',rerank)
    monkeypatch.setattr(module,'source_snapshot',snapshot)
    if missing_window:
        monkeypatch.setattr(module,'align',lambda *args:{'path':[],'coverage':0})
    result=await module.recall(Settings(),object(),object(),request())
    assert result['retrieval_audit']['channels']['vector'][0]['raw_score']==.123456789
    assert len(result['alignment_audit'])==1
    assert result['alignment_audit'][0]['case_id']=='a'
    assert len(result['alignment_audit'][0]['candidate_facts_sha256'])==64
    if missing_window:
        assert result['alignment_audit'][0]['alignment']['path']==[]
        assert not calls and result['candidates']==[]
        assert result['recall_funnel']['recalled']==1 and result['recall_funnel']['aligned']==0
        assert result['candidate_decisions']==[{'case_id':'a','stage':'alignment',
            'reason':'no_window','coverage':0,'matched_problems':0}]
        return
    assert result['recall_funnel']['returned']==result['recall_funnel']['aligned']==1
    assert result['candidate_decisions']==[{'case_id':'a','stage':'selection','reason':'returned'}]
    assert calls==['window_rerank']
    assert result['candidates'][0]['anchor_date']=='2026-01-01'
    assert result['alignment_audit'][0]['alignment']==result['candidates'][0]['alignment']
    assert result['eligible_cases']==1
    assert result['api_version']=='experience-recall-v1'


async def test_query_extraction_failure_is_not_zero_similarity(monkeypatch):
    async def extract(self,row):return ExtractedRecord(record_key=row.record_key,configuration='test',facts=[],status='failed')
    monkeypatch.setattr(module.Extractor,'extract',extract)
    with pytest.raises(ValueError,match='抽取失败'):
        await module.recall(Settings(),object(),object(),request())


def test_task_focus_uses_only_current_observed_problems(make_fact):
    facts=[make_fact(concept='肺部感染',system='呼吸系统'),
           make_fact(concept='脑梗死',critical=True),
           make_fact(concept='发热',role='planned'),
           make_fact(concept='休克',polarity='absent')]
    assert module.task_focus(facts,['呼吸支持演变','发热状态','休克'])==['肺部感染']
    assert set(module.task_focus(facts,['未知问题']))=={'肺部感染','脑梗死'}


def test_endpoint_uses_latest_known_state_and_excludes_future(make_fact):
    query=make_fact(0,state='improving')
    old=make_fact(0,state='improving');recent=make_fact(1,state='worsening')
    future=make_fact(2,state='improving')
    result=module.endpoint_comparison([query],[old,recent,future],[query.concept],recent.archive_date)
    assert result['pairs'][0]['candidate_fact']==recent.id
    assert result['pairs'][0]['status']=='conflict'
    assert future.id not in str(result)
    assert result['score']==0


def test_endpoint_missing_state_is_not_a_negative(make_fact):
    query=make_fact(0)
    result=module.endpoint_comparison([query],[],[query.concept],query.archive_date)
    assert result['pairs']==[] and result['conflicts']==[]
    assert result['unmatched']==[query.id]


def snapshot_document():
    return {'document_id':'SEGMENT','document_time':'2026-01-01T00:00:00+08:00',
        'available_at':None,'availability_basis':'summary_snapshot',
        'snapshot_at':'2026-02-03T00:00:00+08:00','source_id':'SUM_1_0_0',
        'source_version':'a'*64,'document_time_basis':'event_date','text':'肺部感染'}


def test_snapshot_time_is_separate_from_unknown_first_availability():
    value=request(analysis_scope='retrospective_summary',documents=[snapshot_document()])
    assert value.documents[0].available_at is None
    assert value.documents[0].snapshot_at>value.anchor_time
    with pytest.raises(ValueError,match='回顾性'):
        request(documents=[snapshot_document()])
    with pytest.raises(ValueError):
        request(analysis_scope='strict_historical',documents=[snapshot_document()])


@pytest.mark.parametrize('changes',[
    {'available_at':'2026-01-01T00:00:00+08:00'},
    {'source_id':None},{'source_version':None},{'snapshot_at':None},
    {'document_time':'2026-01-03T00:00:00+08:00'}])
def test_snapshot_provenance_cannot_fake_availability_or_omit_binding(changes):
    with pytest.raises(ValueError):
        request(analysis_scope='retrospective_summary',documents=[{**snapshot_document(),**changes}])


def test_unknown_availability_is_explicit_and_retrospective_only():
    doc={**snapshot_document(),'availability_basis':'unknown','snapshot_at':None,'source_version':None}
    assert request(analysis_scope='retrospective_summary',documents=[doc]).documents[0].available_at is None
    with pytest.raises(ValueError):request(documents=[doc])
    with pytest.raises(ValueError):request(documents=[{**doc,'availability_basis':'document_timestamp'}])


async def test_unalignable_candidate_does_not_abort_other_case_recall(monkeypatch,make_fact):
    facts = [make_fact(index,state=state) for index,state in enumerate(
        ('stable','worsening','improving','worsening','resolved'))]

    async def extract(self,row):
        return ExtractedRecord(record_key=row.record_key,configuration='test',facts=facts)

    def load_cases(self):
        return {case_id:{'patient_id':case_id,'input_kind':'summary_day','facts':observations,
                        'records':[],'warnings':[]}
                for case_id,observations in [('TOO_SHORT',facts[:1]),('ALIGNS',facts)]}

    async def retrieve(self,query,candidates,focus,**kwargs):
        return [{'case_id':case_id,'fusion_score':1,'channels':{}} for case_id in candidates]

    async def rerank(providers,settings,query,candidates,focus,aligned,*args,**kwargs):
        assert set(candidates) == {'ALIGNS'}
        return [{**item,'rerank_score':.8} for item in aligned],{}

    monkeypatch.setattr(module.Extractor,'extract',extract)
    monkeypatch.setattr(module.Engine,'load_recall_cases',load_cases)
    monkeypatch.setattr(module.HybridRetriever,'retrieve',retrieve)
    monkeypatch.setattr(module,'rerank_candidates',rerank)
    monkeypatch.setattr(module,'source_snapshot',lambda store,candidate:{'record_id':'1'})
    result = await module.recall(Settings(),object(),object(),request(anchor_time='2026-01-06T23:59:00+08:00'))
    assert [item['case_id'] for item in result['candidates']] == ['ALIGNS']
    assert result['recall_funnel']['recalled'] == 2
    assert result['recall_funnel']['aligned'] == 1
    assert {'case_id':'TOO_SHORT','stage':'alignment','reason':'no_window',
            'coverage':0,'matched_problems':0} in result['candidate_decisions']


async def test_formal_recall_orders_and_cuts_by_the_primary_condition(monkeypatch,make_fact):
    """The formal entry, not only rerank_candidates(), must keep the primary item in front."""
    fever=make_fact(0,concept='发热',quote='发热39℃')
    patient_fever=make_fact(1,concept='发热',quote='发热38.5℃')
    patient_coma=make_fact(1,concept='昏迷',quote='昏迷，呼之不应')

    async def extract(self,row):
        return ExtractedRecord(record_key=row.record_key,configuration='test',facts=[fever])
    def load_cases(self):
        return {'FEVER':{'patient_id':'P1','input_kind':'summary_day','facts':[patient_fever],
                         'records':[],'warnings':[]},
                'COMA':{'patient_id':'P2','input_kind':'summary_day','facts':[patient_coma],
                        'records':[],'warnings':[]}}
    async def retrieve(self,query,candidates,focus,**kwargs):
        return [{'case_id':case_id,'fusion_score':1,'channels':{}} for case_id in ('COMA','FEVER')]
    def frames(facts,focus):
        return facts
    def deep(candidate):
        return any(f.concept=='昏迷' for f in candidate)
    def align(query,candidate,focus):
        return {'path':[{'candidate_date':'2026-01-02'}],'candidate_window':['2026-01-01','2026-01-02'],
                'coverage':9 if deep(candidate) else 1,'score':.9 if deep(candidate) else .1}
    def compare(query,candidate,alignment,focus,extra=None):
        return {'matched':1,'coverage':1,'items':[]}
    def endpoint(query,candidate,focus,end,extra=None):
        coverage=9 if deep(candidate) else 1
        return {'pairs':[],'conflicts':[],'unmatched':[],'cost':0.0,'coverage':coverage,
                'score':.9 if deep(candidate) else .1,
                'problem_comparison':{'matched':1,'coverage':coverage,'items':[]}}
    class Provider:
        async def rerank(self,query,docs):
            return [1.0 if '发热' in d else 0.0 for d in docs]
    monkeypatch.setattr(module.Extractor,'extract',extract)
    monkeypatch.setattr(module.Engine,'load_recall_cases',load_cases)
    monkeypatch.setattr(module.HybridRetriever,'retrieve',retrieve)
    monkeypatch.setattr(module,'build_frames',frames)
    monkeypatch.setattr(module,'align',align)
    monkeypatch.setattr(module,'problem_comparison',compare)
    monkeypatch.setattr(module,'endpoint_comparison',endpoint)
    monkeypatch.setattr(module,'source_snapshot',lambda store,candidate:{'record_id':'1'})
    primary=request(top_k=1,comparison_requirements=[
        {'topic':'发热','priority':'primary','required_topics':['发热']}])
    result=await module.recall(Settings(),object(),Provider(),primary)
    assert [item['case_id'] for item in result['candidates']]==['FEVER']
    assert result['rerank_audit']['primary_concepts']==['发热']
    assert result['rerank_audit']['final_order'][0]['case_id']=='FEVER'
    assert {'case_id':'COMA','stage':'selection','reason':'outside_top_k'} in result['candidate_decisions']
    # Without a primary condition the older keys still decide: COMA has the better coverage.
    support=request(top_k=1,comparison_requirements=[
        {'topic':'发热','priority':'support','required_topics':['发热']}])
    unchanged=await module.recall(Settings(),object(),Provider(),support)
    assert [item['case_id'] for item in unchanged['candidates']]==['COMA']
    assert unchanged['rerank_audit']['primary_concepts']==[]
