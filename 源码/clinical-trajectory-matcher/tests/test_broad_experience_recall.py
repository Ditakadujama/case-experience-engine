from copy import deepcopy
import pytest
from clinical_matcher import broad_experience_recall as broad
from clinical_matcher.config import Settings
from clinical_matcher.models import ExperienceRecallRequest


def candidate(facts, pid='HISTORY'):
    return {'patient_id':pid,'input_kind':'summary_day','facts':facts,'records':[], 'warnings':[]}


def test_broad_state_recall_uses_pre_anchor_state_not_later_content(make_fact):
    facts=[make_fact(0,concept='肺部感染'),make_fact(1,concept='未来标记')]
    cases={'h':candidate(facts)}
    first=broad.state_candidates(cases,'肺部感染',set())
    cases['h']['facts'][1]=make_fact(1,concept='截然不同的后续结局')
    assert broad.state_candidates(cases,'肺部感染',set())==first
    assert first[0]['anchor_date']=='2026-01-01'
    assert first[0]['comparability']=='UNCONFIRMED'


def test_broad_allows_zero_overlap_and_excludes_query_and_cohort(make_fact):
    fs=[make_fact(0),make_fact(1)]
    cases={pid:candidate(fs,pid) for pid in ['CURRENT','COHORT','HISTORY']}
    rows=broad.state_candidates(cases,'完全没有字面关联',{'CURRENT','COHORT'})
    assert [r['patient_id'] for r in rows]==['HISTORY']
    assert rows[0]['similarity_score']==0


def test_broad_does_not_make_a_followup_from_a_single_date(make_fact):
    assert broad.state_candidates({'h':candidate([make_fact(0)])},'下肢无力',set())==[]
    assert broad.state_candidates({'h':candidate([make_fact(0),make_fact(8)])},'下肢无力',set())==[]


async def test_broad_recall_never_calls_extraction_embeddings_or_writes_query(monkeypatch,make_fact):
    class Forbidden:
        def __getattr__(self,name):raise AssertionError('No provider or query-index call: '+name)
    cases={'h':candidate([make_fact(0),make_fact(1)])}
    monkeypatch.setattr(broad.Engine,'load_recall_cases',lambda self:deepcopy(cases))
    monkeypatch.setattr(broad,'source_snapshot',lambda store,c:{'record_id':'1'})
    req=ExperienceRecallRequest(query_patient_id='CURRENT',anchor_time='2026-01-02T23:59:00+08:00',
        documents=[{'document_id':'D','document_time':'2026-01-01T00:00:00+08:00',
                    'available_at':'2026-01-01T00:00:00+08:00','text':'下肢无力'}])
    result=await broad.recall(Settings(),Forbidden(),Forbidden(),req)
    assert result['recall_mode']=='broad' and result['query_indexing'] is False
    assert result['candidates'][0]['patient_id']=='HISTORY'
    assert result['candidates'][0]['source_snapshot']=={'record_id':'1'}
