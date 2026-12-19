import json
import os

import httpx
import pytest

from case_experience.app import create_app
from case_experience.audit import latest_saved_result
from case_experience.config import Settings
from case_experience.demo import sample_request


def save(root,name,stamp,patient='A',filename='answer_response.json',**updates):
    folder=root/name;folder.mkdir(exist_ok=True)
    request={'query_patient_id':patient,'request_id':name}
    result={'mode':'live','status':'READY','data_source':'test.source','answer':'saved answer'}
    result.update(updates)
    (folder/'00_question.json').write_text(json.dumps(request))
    path=folder/filename;path.write_text(json.dumps(result));os.utime(path,(stamp,stamp))
    return path


def test_saved_results_isolate_patients_sources_modes_and_incomplete_runs(tmp_path):
    save(tmp_path,'valid',1)
    save(tmp_path,'other_patient',2,patient='B')
    save(tmp_path,'other_source',3,data_source='other.source')
    save(tmp_path,'demo',4,mode='demo')
    save(tmp_path,'failed',5,status='UNVERIFIED')
    broken=save(tmp_path,'broken',6);broken.write_text('{');os.utime(broken,(6,6))
    save(tmp_path,'CROSS_child',7)
    result=latest_saved_result(tmp_path,'live','test.source','A')
    assert result['request']['request_id']=='valid' and result['action']=='answer'
    assert result['saved_at'].startswith('1970-01-01')
    assert latest_saved_result(tmp_path,'live','test.source','missing') is None
    save(tmp_path,'new',8)
    assert latest_saved_result(tmp_path,'live','test.source','A')['request']['request_id']=='new'


def test_saved_answer_does_not_get_replaced_by_its_intermediate_experience(tmp_path):
    save(tmp_path,'answer',1)
    save(tmp_path,'answer',2,filename='response.json',case_useful=True,
         case_experience_bundle={'units':[]})
    result=latest_saved_result(tmp_path,'live','test.source','A')
    assert result['action']=='answer' and result['result']['answer']=='saved answer'


def test_saved_build_and_cross_check_are_distinct_workspaces(tmp_path):
    save(tmp_path,'build',1,filename='response.json',data_source=None,case_useful=True,
         case_experience_bundle={'units':[]},provenance={'data_source':'test.source'})
    # Build responses store their source in provenance, not the top level.
    path=tmp_path/'build/response.json';data=json.loads(path.read_text());data.pop('data_source')
    path.write_text(json.dumps(data));os.utime(path,(1,1))
    save(tmp_path,'cross',2,filename='cross_check_response.json',comparison={'summary':'review'})
    assert latest_saved_result(tmp_path,'live','test.source','A')['action']=='build'
    assert latest_saved_result(tmp_path,'live','test.source','A','cross-check')['action']=='cross-check'


@pytest.mark.asyncio
async def test_completed_build_is_replayed_after_app_restart_without_running_models(tmp_path):
    settings=Settings(mode='demo',data_dir=tmp_path/'data',runs_dir=tmp_path/'runs')
    request=sample_request().model_dump(mode='json')
    app=create_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            built=await client.post('/case-experience/v1/build',json=request)
            assert built.json()['status']=='READY'
    app=create_app(settings)
    def forbidden(*args,**kwargs):raise AssertionError('Replaying must not invoke models')
    app.state.engine.models.call=forbidden
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            response=await client.get('/case-experience/v1/results/latest',params={'patient_id':request['query_patient_id']})
            assert response.status_code==200
            assert response.json()['result']==built.json()
            assert response.json()['request']['doctor_question']==request['doctor_question']
            assert response.json()['action']=='build'
            assert response.headers['cache-control']=='no-store'
            assert (await client.get('/case-experience/v1/results/latest',params={'patient_id':'missing'})).status_code==404
            assert (await client.get('/case-experience/v1/results/latest')).status_code==422
            assert (await client.get('/case-experience/v1/results/latest',params={'patient_id':'A','workspace':'invalid'})).status_code==422
