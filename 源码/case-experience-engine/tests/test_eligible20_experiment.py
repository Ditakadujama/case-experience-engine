import importlib.util
from pathlib import Path
import sys
import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
spec=importlib.util.spec_from_file_location('eligible20',ROOT/'scripts/run_eligible20_experiment.py')
exp=importlib.util.module_from_spec(spec);spec.loader.exec_module(exp)

def label(quote='无血管活性药物',date='2026-01-06',doc='D1',state='NOT_IN_USE'):
    return exp.Labels(respiratory_support={'label':'UNKNOWN','reason':'未记录'},
        vasopressor={'label':state,'reason':'原文明示','evidence':[{'document_id':doc,'quote':quote,
            'reported_date':date,'time_basis':'current_document_explicit_state'}]},
        fever={'label':'UNKNOWN','reason':'未记录'})

def test_hidden_source_label_requires_exact_target_day_document_and_quote():
    docs=[{'document_id':'D1','text':'目前无血管活性药物维持血压。','document_time':'2026-01-06T10:00:00+08:00','availability_proxy':'2026-01-06T23:59:59+08:00'}]
    exp.verify_labels(label(),docs,'2026-01-06')
    for bad in (label(quote='未使用去甲肾上腺素'),label(date='2026-01-05'),label(doc='OTHER'),label(state='YES')):
        with pytest.raises(ValueError):exp.verify_labels(bad,docs,'2026-01-06')
    with pytest.raises(ValueError):exp.verify_labels(label(),[{**docs[0],'availability_proxy':'2026-01-07T00:00:00+08:00'}],'2026-01-06')

def test_minimum_patient_count_uses_actual_patterns_not_provenance():
    bundle={'case_useful':True,'case_evidence_units':[],'contrastive_patterns':[]}
    for field in exp.BUNDLE_GOALS:bundle[field]=[]
    for n in range(3):
        bundle['case_evidence_units'].append({'id':str(n),'case_id':f'P{n}','comparison_topic':'呼吸支持',
            'event_refs':[str(n)],'source_refs':[str(n)],'events':[{'event_id':str(n),'relative_hours':24,
                'source_refs':[{'source_id':str(n),'quote':'机械通气'}]}]})
    pattern={'comparison_topic':'呼吸支持','evidence_refs':['0','1'],'case_ids':['P0','P1']}
    bundle['trajectory_branches']=[pattern]
    response={'status':'READY','case_useful':True,'case_experience_bundle':bundle,'provenance':{'case_ids':['P0','P1','P2']}}
    with pytest.raises(ValueError,match='LESS_THAN_THREE'):exp.verify_selected_pack(response,set())
    pattern.update(evidence_refs=['0','1','2'],case_ids=['P0','P1','P2'])
    assert exp.verify_selected_pack(response,set())=={'P0','P1','P2'}
    with pytest.raises(ValueError,match='HELDOUT'):exp.verify_selected_pack(response,{'P2'})
    bundle['case_evidence_units'][2]['events'][0]['relative_hours']=0
    with pytest.raises(ValueError,match='NO_FUTURE_EVENT'):exp.verify_selected_pack(response,set())

@pytest.mark.asyncio
@pytest.mark.parametrize('recall_mode',['strict','broad'])
async def test_four_arms_use_same_input_same_pack_and_never_read_gold(monkeypatch,tmp_path,recall_mode):
    settings=exp.Settings.load();formal=tmp_path/('bank_800_broad' if recall_mode=='broad' else 'bank_800')/'formal'
    request=exp.BuildRequest(request_id='TEST',query_patient_id='heldout',query_anchor_time='2026-01-03T23:59:59+08:00',
        doctor_question='预测三天后状态',current_patient_key_context={'patient_summary':'当前机械通气'},analysis_scope='retrospective_summary',experience_recall_mode=recall_mode)
    bundle={'case_useful':True,'case_evidence_units':[{'text':'historical evidence'}]}
    hashes={'code':'unchanged'}
    manifest={'recall_mode':recall_mode,'code_hashes':hashes,'bank_hash':'bank','protocol_hash':'protocol','configuration':settings.public(),
        'strict_evidence_policy':{'evidence_grace_seconds':settings.evidence_grace_seconds},
        'generation':{'answer_timeout_ms':settings.answer_timeout_ms,'max_bundle_chars':settings.max_bundle_chars,'max_input_chars':settings.max_input_chars},
        'prompts':{'current':'current prompt','improved':'improved prompt'},
        'patients':[{'study_id':'S001','request':request.model_dump(mode='json'),'target_date':'2026-01-06',
            'experience_hash':exp.base.digest(bundle),'execution_order':['A','B','C','D']}]}
    exp.base.save(formal/'manifest.json',manifest);exp.base.save(formal/'S001_experience.json',{'case_experience_bundle':bundle})
    exp.base.save(formal/'gold.freeze.json',{'gold_hash':'unused'})
    exp.base.save(formal/'evaluator_only/gold.json',{'secret_future':'MUST_NOT_BE_READ'})
    real_read=exp.base.read
    def read_without_gold(path):
        assert Path(path).name!='gold.json'
        return real_read(path)
    calls=[]
    class FakeModels:
        def __init__(self,*args):pass
        async def forecast(self,prompt,payload,trace):
            calls.append(payload)
            return exp.base.Forecast(respiratory_support='INVASIVE_VENTILATION',vasopressor='UNKNOWN',fever='UNKNOWN',
                respiratory_reason='预测',vasopressor_reason='未知',fever_reason='未知')
        async def call(self,*args):
            return exp.Guard(patient_fact_unsupported=False,case_fact_unsupported=False,case_causality_overreach=False,
                case_probability_overreach=False,case_overrides_fixed_knowledge=False)
    monkeypatch.setattr(exp,'OUT',tmp_path);monkeypatch.setattr(exp,'code_hashes',lambda:hashes)
    monkeypatch.setattr(exp,'bank_hash',lambda:'bank');monkeypatch.setattr(exp,'sha',lambda p:'protocol')
    monkeypatch.setattr(exp.base,'read',read_without_gold);monkeypatch.setattr(exp.base,'PilotModels',FakeModels)
    await exp.run_formal(800,recall_mode)
    rows=[real_read(formal/f'S001_{arm}.json') for arm in 'ABCD']
    assert len(calls)==4 and all(r['status']=='READY' for r in rows)
    assert len({r['current_input_hash'] for r in rows})==1
    assert rows[1]['experience_hash']==rows[3]['experience_hash']==exp.base.digest(bundle)
    assert 'CASE_EXPERIENCE' not in calls[0] and 'CASE_EXPERIENCE' not in calls[2]
    assert calls[1]['CASE_EXPERIENCE']==calls[3]['CASE_EXPERIENCE']==bundle
