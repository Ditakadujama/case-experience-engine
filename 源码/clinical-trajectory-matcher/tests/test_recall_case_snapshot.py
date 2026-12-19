from dataclasses import replace
import json

from clinical_matcher.config import Settings, VALIDATION_VERSION
from clinical_matcher.app import create_app
from clinical_matcher.engine import Engine
from clinical_matcher.extract import segments, validate_fact
from clinical_matcher.models import ExtractedRecord
from clinical_matcher.store import Store
from clinical_matcher.experience_recall import source_snapshot
from test_summary import summary
from fastapi.testclient import TestClient


def test_recall_snapshot_preserves_facts_statuses_and_versions_without_source_bodies(tmp_path):
    settings=replace(Settings(),database=tmp_path/'db')
    store=Store(settings)
    marker='只应在原文中保存的长背景'
    parent=summary(transfer_exam_results='2026-09-10 '+marker*2000)
    store.import_rows([parent])
    rows=store.rows()
    row=rows[0]
    quote='呼吸困难加重。'
    fact=validate_fact({'field':'post_transfer_condition','quote':quote,
        'raw_concept':'呼吸困难','kind':'symptom'},row,segments(row,7000)[0])
    config=settings.fingerprint()
    store.save_extract(row,ExtractedRecord(record_key=row.record_key,configuration=config,
        facts=[fact],status='ready',validation_version=VALIDATION_VERSION))
    store.save_extract(rows[1],ExtractedRecord(record_key=rows[1].record_key,configuration=config,
        facts=[],status='partial',warnings=['合成缺失说明'],validation_version=VALIDATION_VERSION))
    engine=Engine(settings,store)
    complete=engine.load_cases()
    compact=engine.load_recall_cases()
    assert set(compact)==set(complete)
    for key,value in compact.items():
        assert 'rows' not in value and 'clinical_hash' not in value
        for name in value:
            assert value[name]==complete[key][name],name
    value=next(iter(compact.values()))
    assert value['missing_records']==1 and value['incomplete_records']==1
    assert value['facts']==[fact]
    assert '合成缺失说明' in value['warnings']
    assert marker in str(next(iter(complete.values()))['rows'][0].fields)
    assert marker not in json.dumps(compact,default=lambda x:x.model_dump(mode='json'),ensure_ascii=False)
    assert store.recall_cases(config,['not_this_source'])=={}


def test_status_never_loads_full_cases_or_mutates_legacy_validation(tmp_path,monkeypatch):
    settings=replace(Settings(),database=tmp_path/'db')
    store=Store(settings)
    store.import_rows([summary(id='one',patient_id='one'),summary(id='two',patient_id='two')])
    first_by_patient={}
    for row in store.rows():first_by_patient.setdefault(row.patient_id,row)
    config=settings.fingerprint()
    for patient,row in first_by_patient.items():
        fact=validate_fact(dict(field='post_transfer_condition',quote='呼吸困难加重。',
            raw_concept='呼吸困难',kind='symptom'),row,segments(row,7000)[0])
        store.save_extract(row,ExtractedRecord(record_key=row.record_key,configuration=config,facts=[fact],
            validation_version=VALIDATION_VERSION if patient=='one' else 'legacy-unused'))
    def forbidden(*args,**kwargs):raise AssertionError('Status must read only index counts')
    monkeypatch.setattr(Engine,'load_cases',forbidden)
    monkeypatch.setattr(Engine,'load_recall_cases',forbidden)
    monkeypatch.setattr(Store,'rows',forbidden)
    monkeypatch.setattr(Store,'get_extract',forbidden)
    with TestClient(create_app(settings)) as client:
        response=client.get('/api/experience-status')
    assert response.status_code==200
    result=response.json()
    assert result['source_cases']==2 and result['cases_with_facts']==1
    assert result['cases_with_unvalidated_facts']==1
    assert result['query_indexing'] is False
    assert store.recall_status(config,['not_this_source'])=={
        'source_cases':0,'cases_with_facts':0,'cases_with_unvalidated_facts':0}
    with store.connection() as connection:
        versions=[row['version'] for row in connection.execute(
            "SELECT JSON_UNQUOTE(JSON_EXTRACT(payload,'$.validation_version')) version FROM extracts").fetchall()]
    assert sorted(versions)==sorted([VALIDATION_VERSION,'legacy-unused'])


def test_source_proof_covers_all_clinical_fields_and_keeps_immutable_parent_reference(tmp_path):
    import hashlib
    settings=replace(Settings(),database=tmp_path/'db')
    store=Store(settings)
    parent=summary()
    store.import_rows([parent])
    case=next(iter(Engine(settings,store).load_recall_cases().values()))
    proof=source_snapshot(store,case)
    assert proof['proof_version']=='summary-snapshot-2'
    for field in ('post_transfer_condition','transfer_exam_results','transfer_before_or_reason'):
        assert proof[field+'_sha256']==hashlib.sha256(parent.fields[field].encode()).hexdigest()
    assert proof['indexed_source_reference']=={'record_key':parent.record_key,'content_hash':parent.content_hash}
    assert proof['snapshot_times']['generated_at']==parent.metadata['generated_at']
    store.import_rows([summary(transfer_exam_results='2026-09-12：仅检查字段更新。')])
    # A captured candidate resolves its exact retained version, not the latest row.
    assert source_snapshot(store,case)==proof
    import pytest
    with pytest.raises(ValueError,match='身份或版本'):
        source_snapshot(store,{**case,'patient_id':'ANOTHER_PATIENT'})
