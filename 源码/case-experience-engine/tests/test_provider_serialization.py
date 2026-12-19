import hashlib
import json

import httpx
import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('global_limit,evidence_limit,expected',[(12000,10000,10000),(7000,10000,7000),(12000,6000,6000)])
async def test_evidence_budget_respects_stage_and_global_limits(tmp_path,global_limit,evidence_limit,expected):
    from case_experience.models import SliceBatch
    captured=[]
    def reply(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'{"cases":[]}'}}]})
    settings=Settings(mode='live',llm_base='https://model.invalid',max_output_tokens=global_limit,
                      evidence_output_tokens=evidence_limit,llm_min_interval=0)
    trace=Trace(tmp_path,'EVIDENCE_BUDGET',settings)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        await Models(settings,client).call('evidence',{},SliceBatch,trace)
    assert captured[0]['max_tokens']==expected
    assert settings.public()['evidence_output_tokens']==evidence_limit

from case_experience.adapters import ServiceError
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.models import Guard
from case_experience.models import AnswerDraft
from case_experience.provider import Models


def test_model_limitations_bound_preserves_saved_slices_with_added_coverage_warnings():
    from pydantic import ValidationError
    from case_experience.models import EvidenceSlice,SliceBatch
    value={'case_id':'CASE','relevant_similarity':[],'important_differences':[],
           'limitations':[f'限制{i}' for i in range(12)],
           'event_refs':[],'treatment_refs':[],'source_refs':[]}
    generated=SliceBatch.model_validate({'cases':[value]}).cases[0]
    generated.limitations.append('程序补充的后续资料覆盖告警')
    restored=EvidenceSlice.model_validate(generated.model_dump())
    assert restored.limitations[-1]=='程序补充的后续资料覆盖告警'
    with pytest.raises(ValidationError):
        SliceBatch.model_validate({'cases':[generated.model_dump()]})


async def test_opt_in_compact_json_preserves_all_fields_and_records_exact_wire_hash(tmp_path):
    payload={'synthetic_events':[{'id':f'E{i}','text':'合成记录','missing':None,'flags':[False,True]} for i in range(50)]}
    compact=json.dumps(payload,ensure_ascii=False,separators=(',',':'))
    assert len(compact)>1000 and len(json.dumps(payload,ensure_ascii=False))>len(compact)+1
    settings=Settings(mode='demo',runs_dir=tmp_path,llm_base='http://model',
                      max_input_chars=len(compact)+1,llm_min_interval=0)
    captured=[]
    def reply(request):
        captured.append(json.loads(request.content)['messages'][1]['content'])
        output={name:False for name in ['patient_fact_unsupported','case_fact_unsupported','case_causality_overreach',
                                      'case_probability_overreach','case_overrides_fixed_knowledge']}
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(output)}}]})
    trace=Trace(tmp_path,'SERIALIZATION_TEST',settings)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        models=Models(settings,client)
        with pytest.raises(ServiceError,match='MODEL_INPUT_LIMIT') as rejected:
            await models.call('guard',payload,Guard,trace)
        assert not captured
        expected_details={'stage':'guard','input_chars':len(json.dumps(payload,ensure_ascii=False)),
                          'max_input_chars':settings.max_input_chars}
        assert rejected.value.details==expected_details
        record,=trace.path.glob('model_guard_*_input_limit.json')
        assert json.loads(record.read_text())==expected_details
        assert settings.public()['max_input_chars']==settings.max_input_chars
        await models.call('guard',payload,Guard,trace,compact_json=True)
    assert captured==[compact] and json.loads(captured[0])==payload
    records=[json.loads(path.read_text()) for path in trace.path.glob('model_guard_*.json')]
    record=next(row for row in records if row.get('status')=='validated')
    assert record['input_serialization']=='compact_json'
    assert record['encoded_input_sha256']==hashlib.sha256(compact.encode()).hexdigest()


@pytest.mark.parametrize('global_limit,answer_limit,expected',[(7000,6000,6000),(7000,2000,2000),(3000,6000,3000),(7000,9000,7000)])
@pytest.mark.parametrize('finish',['stop','length'])
async def test_answer_budget_obeys_both_limits_and_never_publishes_incomplete_output(tmp_path,global_limit,answer_limit,expected,finish):
    payload={'SYNTHETIC_INPUT':'核查合成记录'}
    text='合成内容。'*1000
    captured=[]
    def reply(request):
        body=json.loads(request.content);captured.append(body)
        assert body['max_tokens']==expected
        return httpx.Response(200,json={'choices':[{'finish_reason':finish,'message':{'content':text}}]})
    settings=Settings(mode='demo',runs_dir=tmp_path,llm_base='http://model',
                      max_output_tokens=global_limit,reasoner_output_tokens=answer_limit,llm_min_interval=0)
    trace=Trace(tmp_path,'ANSWER_BUDGET_TEST',settings)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        models=Models(settings,client)
        if finish=='length':
            with pytest.raises(ServiceError,match='MODEL_OUTPUT_INCOMPLETE'):
                await models.call('reasoner',payload,AnswerDraft,trace,reasoner=True)
        else:
            result=await models.call('reasoner',payload,AnswerDraft,trace,reasoner=True)
            assert result.answer==text
    records=[json.loads(path.read_text()) for path in trace.path.glob('model_reasoner_*.json')]
    received=next(record for record in records if record.get('status') in {'received','validated'})
    assert received['max_output_tokens']==expected
    assert received['input_chars']==len(captured[0]['messages'][1]['content'])
    assert (received['status']=='validated')==(finish=='stop')
    assert settings.public()['reasoner_output_tokens']==answer_limit
    assert settings.public()['max_output_tokens']==global_limit
