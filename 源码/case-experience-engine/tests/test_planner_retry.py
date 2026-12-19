import pytest
from pydantic import ValidationError

from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.demo import DemoModels, sample_request
from case_experience.engine import Engine
from case_experience.models import Plan


@pytest.mark.asyncio
@pytest.mark.parametrize('second_valid',[True,False])
async def test_plan_retries_capacity_validation_only_once(tmp_path,second_valid):
    class Planner(DemoModels):
        def __init__(self):
            self.payloads=[]

        async def call(self,stage,payload,schema,trace,reasoner=False):
            self.payloads.append(payload)
            if len(self.payloads)==1 or not second_valid:
                return schema.model_validate({
                    'need_case_experience':True,'task_description':'test',
                    'case_goals':['TRAJECTORY'],'case_utility_query':'test',
                    'focus':['A','B','C'],
                    'comparison_requirements':[
                        {'topic':topic,'goals':['TRAJECTORY'],'reason':'test',
                         'required_topics':[f'{topic}{i}' for i in range(8)]}
                        for topic in ('A','B','C')]})
            return await super().call(stage,payload,schema,trace,reasoner)

    settings=Settings(mode='demo',runs_dir=tmp_path)
    model=Planner()
    engine=Engine(settings,None,None,model)
    request=sample_request()
    trace=Trace(tmp_path,request.request_id,settings)
    if second_valid:
        assert isinstance(await engine.plan(request,trace),Plan)
    else:
        with pytest.raises(ValidationError):
            await engine.plan(request,trace)
    assert len(model.payloads)==2
    assert model.payloads[1]['CURRENT_PATIENT']==model.payloads[0]['CURRENT_PATIENT']
    assert model.payloads[1]['validation_feedback']
    assert (trace.path/'planner_validation_feedback.json').is_file()
