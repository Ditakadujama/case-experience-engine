import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import run_eligible100_experiment as replication


def test_new_replication_preserves_original_and_excludes_previous_patients(monkeypatch,tmp_path):
    old=tmp_path/'old';new=tmp_path/'new';base=replication.base
    monkeypatch.setattr(replication,'ORIGINAL',old);monkeypatch.setattr(replication,'OUT',new)
    base.save(old/'bank_800_broad/formal/manifest.json',{'patients':[{'study_id':'S001'}]})
    base.save(old/'selection_plan.private.json',{'candidates':[{'study_id':'S001'},{'study_id':'S002'}]})
    failed=old/'evaluator_only/labels/S002.json';base.save(failed,{'status':'FAILED','error_type':'ValidationError'})
    for path in [old/'model_inputs',old/'prepared',old/'evaluator_only/records']:
        path.mkdir(parents=True,exist_ok=True)
    original=failed.read_bytes()
    replication.prepare()
    assert [e['study_id'] for e in base.read(new/'selection_plan.private.json')['candidates']]==['S002']
    assert failed.read_bytes()==original==(new/'evaluator_only/labels/S002.json').read_bytes()
    assert (new/'evaluator_only/records').is_symlink()


def test_source_review_rejects_missing_document_read_or_changed_source(monkeypatch,tmp_path):
    monkeypatch.setattr(replication,'OUT',tmp_path)
    entry={'study_id':'S001','target_date':'2026-01-06'}
    doc={'document_id':'D1','document_time':'2026-01-06T10:00:00+08:00','availability_proxy':'2026-01-06T23:59:59+08:00',
         'category':'病程','title':'查房','text':'当日最高体温38.3℃。'}
    replication.base.save(tmp_path/'evaluator_only/records/S001.json',{'window_documents':[doc]})
    label=tmp_path/'evaluator_only/labels/S001.json';replication.base.save(label,{'status':'SOURCE_CHECKED'})
    labels={'respiratory_support':{'label':'UNKNOWN','reason':'未记录'},'vasopressor':{'label':'UNKNOWN','reason':'未记录'},
            'fever':{'label':'FEVER','reason':'当日最高体温','evidence':[{'document_id':'D1','quote':'当日最高体温38.3℃','reported_date':'2026-01-06','time_basis':'current_document_explicit_state'}]}}
    review={'study_id':'S001','target_date':entry['target_date'],'target_documents_hash':replication.base.digest([doc]),
            'source_hash':replication.base.digest(replication.reduced([doc])),'annotation_sha256':replication.exp.sha(label),
            'full_target_documents_read':['D1'],'stage':'source_only_before_formal_predictions',
            'reviewer':'execution_agent_source_evidence_review_not_doctor','verified_labels':labels}
    assert replication.verify_review(entry,review)==1
    with pytest.raises(AssertionError):replication.verify_review(entry,{**review,'full_target_documents_read':[]})
    replication.base.save(label,{'status':'changed'})
    with pytest.raises(AssertionError):replication.verify_review(entry,review)


@pytest.mark.asyncio
async def test_100_patient_run_is_400_unique_arms_and_does_not_read_gold(monkeypatch,tmp_path):
    exp=replication.exp;base=replication.base;settings=exp.Settings.load();formal=tmp_path/'formal'
    hashes={'code':'frozen'};entries=[]
    bundle={'case_useful':True,'case_evidence_units':[{'text':'history'}]}
    for n in range(100):
        sid=f'S{n+1:03d}'
        req=exp.BuildRequest(request_id=sid,query_patient_id=sid,query_anchor_time='2026-01-03T23:59:59+08:00',
            doctor_question='预测后续',current_patient_key_context={'patient_summary':'当前机械通气'},analysis_scope='retrospective_summary',experience_recall_mode='broad')
        entries.append({'study_id':sid,'request':req.model_dump(mode='json'),'target_date':'2026-01-06',
                        'experience_hash':base.digest(bundle),'execution_order':['A','B','C','D']})
        base.save(formal/f'{sid}_experience.json',{'case_experience_bundle':bundle})
    manifest={'recall_mode':'broad','code_hashes':hashes,'bank_hash':'bank','protocol_hash':'protocol','configuration':settings.public(),
              'strict_evidence_policy':{'evidence_grace_seconds':settings.evidence_grace_seconds},
              'generation':{'answer_timeout_ms':settings.answer_timeout_ms,'max_bundle_chars':settings.max_bundle_chars,'max_input_chars':settings.max_input_chars},
              'prompts':{'current':'current','improved':'improved'},'patients':entries}
    base.save(formal/'manifest.json',manifest);base.save(formal/'gold.freeze.json',{'gold_hash':'unused'})
    base.save(formal/'evaluator_only/gold.json',{'hidden':'MUST_NOT_BE_READ'})
    read=base.read
    def no_gold(path):
        assert Path(path).name!='gold.json'
        return read(path)
    calls=[]
    class Models:
        def __init__(self,*args):pass
        async def forecast(self,prompt,payload,trace):
            calls.append(payload)
            return base.Forecast(respiratory_support='INVASIVE_VENTILATION',vasopressor='UNKNOWN',fever='UNKNOWN',
                                 respiratory_reason='预测',vasopressor_reason='未知',fever_reason='未知')
        async def call(self,*args):
            return exp.Guard(patient_fact_unsupported=False,case_fact_unsupported=False,case_causality_overreach=False,
                             case_probability_overreach=False,case_overrides_fixed_knowledge=False)
    monkeypatch.setattr(exp,'bank_folder',lambda *a:tmp_path);monkeypatch.setattr(exp,'code_hashes',lambda:hashes)
    monkeypatch.setattr(exp,'bank_hash',lambda:'bank');monkeypatch.setattr(exp,'sha',lambda p:'protocol')
    monkeypatch.setattr(base,'read',no_gold);monkeypatch.setattr(base,'PilotModels',Models)
    await exp.run_formal(800,'broad')
    assert len(calls)==400 and len(list(formal.glob('S???_[ABCD].json')))==400
    for sid in [e['study_id'] for e in entries]:
        rows=[read(formal/f'{sid}_{arm}.json') for arm in 'ABCD']
        assert all(r['status']=='READY' for r in rows)
        assert len({r['current_input_hash'] for r in rows})==1
        assert rows[1]['experience_hash']==rows[3]['experience_hash']==base.digest(bundle)
