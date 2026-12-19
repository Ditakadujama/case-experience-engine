import pytest
from case_experience.broad_experience import build,validate
from case_experience.config import Settings
from case_experience.demo import sample_request
from case_experience.models import BuildRequest
from case_experience.engine import Engine,validate_bundle
from case_experience.summary_source import parse_summary,ZONE
from case_experience.temporal import make_past,BoundaryError
from datetime import datetime
from test_summary_source import record


class Trace:
    trace_id='BROAD_TEST'
    def __init__(self):self.diagnostics={};self.files={}
    def save(self,name,value):self.files[name]=value
    def stage(self,name):
        class Stage:
            async def __aenter__(self):pass
            async def __aexit__(self,*args):pass
        return Stage()


def setup(tmp_path,changed=False,excluded=False):
    timeline=parse_summary(record('HISTORY'))
    case=make_past(timeline,datetime(2026,1,1,tzinfo=ZONE),allow_retrospective=True)
    class Retriever:
        async def search(self,request,plan,trace):
            assert request.experience_recall_mode=='broad' and plan is None
            return [case]
    class Source:
        async def get(self,cid):
            assert cid==timeline.case_id
            if changed:timeline.events[0].text+='版本改变'
            return timeline
    class Models:
        async def call(self,*args,**kwargs):raise AssertionError('Broad source excerpts must not invoke a model')
    settings=Settings(mode='live',source_kind='icu_summary',source_db_name='test_db',runs_dir=tmp_path)
    engine=Engine(settings,None,Source(),Models(),Retriever())
    req=sample_request();req.experience_recall_mode='broad';req.analysis_scope='retrospective_summary'
    if excluded:req.excluded_patient_ids=['HISTORY']
    return engine,req,Trace()


def test_default_build_request_remains_strict():
    assert sample_request().experience_recall_mode=='strict'
    with pytest.raises(ValueError):BuildRequest.model_validate({**sample_request().model_dump(),'experience_recall_mode':'anything'})


async def test_broad_one_patient_is_real_cited_followup_without_model_calls(tmp_path):
    engine,req,trace=setup(tmp_path)
    result=await engine._build(req,trace)
    assert result.status=='READY' and result.case_useful
    assert result.provenance['recall_mode']=='broad'
    assert result.provenance['comparability']=='UNCONFIRMED'
    bundle=result.case_experience_bundle
    assert len(validate(bundle,set()))==1
    unit=bundle.case_evidence_units[0]
    assert unit['source_support']=={'summary_sources_present':True,
        'original_fact_support':'UNVERIFIED','historical_availability':'UNKNOWN'}
    assert any(e['relative_hours']>0 for e in unit['events'])
    assert any(e['relative_hours']<=0 for e in unit['events'])
    assert all(unit['text'] in ref['quote'] for e in unit['events'] if e['relative_hours']>0 for ref in e['source_refs'])



@pytest.mark.parametrize('changed,excluded',[(True,False),(False,True)])
async def test_broad_rejects_changed_sources_and_heldout_patients(tmp_path,changed,excluded):
    engine,req,trace=setup(tmp_path,changed,excluded)
    result=await build(engine,req,trace)
    assert result.status=='NO_USABLE_CASE' and result.case_useful is False
    assert trace.files['broad_source_rejections']


async def test_broad_validator_rejects_invented_future_and_missing_followup(tmp_path):
    engine,req,trace=setup(tmp_path);result=await build(engine,req,trace)
    bundle=result.case_experience_bundle.model_copy(deep=True)
    bundle.case_evidence_units[0]['text']='无来源的治疗成功'
    with pytest.raises(BoundaryError,match='后续原文'):validate(bundle,set())
    bundle=result.case_experience_bundle.model_copy(deep=True)
    for e in bundle.case_evidence_units[0]['events']:e['relative_hours']=0
    with pytest.raises(BoundaryError,match='缺少后续事件'):validate(bundle,set())
