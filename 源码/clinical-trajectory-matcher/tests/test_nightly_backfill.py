import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from clinical_matcher.app import create_app
from clinical_matcher.config import Settings, VALIDATION_VERSION
from clinical_matcher.engine import Engine
from clinical_matcher.models import ExtractedRecord
from clinical_matcher.reuse import rebind, same_input, reuse_unchanged_facts
from clinical_matcher.summary import project_summary
from clinical_matcher.extract import segments, validate_fact
from clinical_matcher.store import Store
from test_app import wait_job
from test_engine import put_case, OptimisticProvider
from test_summary import summary

spec = importlib.util.spec_from_file_location('nightly', Path(__file__).parents[1]/'scripts/nightly_backfill.py')
nightly = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nightly)


def test_window_uses_shanghai_and_has_exclusive_end():
    tz = ZoneInfo('Asia/Shanghai')
    at = lambda h, m=0: datetime(2026, 10, 31, h, m, tzinfo=tz)
    assert nightly.window(at(1, 59)) is None
    assert nightly.window(at(2)) == at(4)
    assert nightly.window(at(3, 59)) == at(4)
    assert nightly.window(at(4)) is None


def test_queue_resume_versions_retries_and_oldest_first():
    cases = [{'case_key': x, 'version': x+'-v1', 'first_date': day} for x, day in
             [('old', '2020-01-01'), ('new', '2026-01-01'), ('blocked', '2010-01-01')]]
    state = {'completed': {'old': 'old-v0'}, 'failures': {'blocked-v1': 3}, 'resume_case': 'new'}
    runnable, blocked = nightly.backlog(cases, state)
    assert [c['case_key'] for c in runnable] == ['new', 'old']
    assert [c['case_key'] for c in blocked] == ['blocked']
    state['resume_case'] = None
    state['completed']['old'] = 'old-v1'
    assert [c['case_key'] for c in nightly.backlog(cases, state)[0]] == ['new']


def test_paused_build_stays_pending_until_vectors_finish():
    state = {'active': {'case_key': 'c', 'version': 'v'}, 'completed': {}, 'failures': {}}
    nightly.finish_build(state, {'status': 'completed', 'payload': {'paused': True}})
    assert state['resume_case'] == 'c' and not state['completed'] and not state['failures']
    state['active'] = {'case_key': 'c', 'version': 'v'}
    nightly.finish_build(state, {'status': 'completed', 'payload': {'partial': 1, 'failed': 0}})
    assert state['completed'] == {'c': 'v'} and state['resume_case'] is None


def test_sync_resume_preserves_counts_and_finishes_last_page(tmp_path):
    path = tmp_path / 'progress.private.json'
    state = {'sync_started_date': '2026-10-31', 'sync_offset': 100,
             'active': {'payload': {'patient_offset': 100, 'patient_limit': 100}}}
    nightly.finish_sync_page(state, {'payload': {'source_report': {
        'patient_offset': 100, 'patients': 100, 'skipped': {'invalid': 2},
    }}})
    assert state['sync_offset'] == 200 and state['active'] is None
    state['active'] = {'payload': {'patient_offset': 200, 'patient_limit': 100}}
    nightly.save(path, state)

    resumed = json.loads(path.read_text())
    nightly.finish_sync_page(resumed, {'payload': {'source_report': {
        'patient_offset': 200, 'patients': 12, 'skipped': {'invalid': 1, 'empty': 3},
    }}})
    assert resumed['sync_date'] == '2026-10-31'
    assert resumed['sync_offset'] == 0 and resumed['active'] is None
    assert resumed['source_skipped'] == {'invalid': 3, 'empty': 3}
    before = path.read_bytes()
    saved = json.loads(before)
    with pytest.raises(ValueError, match='saved page offset'):
        nightly.finish_sync_page(saved, {'payload': {'source_report': {
            'patient_offset': 100, 'patients': 0, 'skipped': {},
        }}})
    assert saved == json.loads(before)


def test_run_resolves_saved_last_page_without_submitting_another(tmp_path, monkeypatch):
    settings = Settings()
    today = datetime.now(nightly.TZ).date().isoformat()
    state = {
        'identity': nightly.digest([settings.source_db_host, settings.source_db_port,
            settings.source_db_name, settings.source_table, settings.fingerprint(), VALIDATION_VERSION]),
        'completed': {}, 'failures': {}, 'sync_started_date': today,
        'sync_offset': 200, 'source_skipped': {'invalid': 2},
        'active': {'kind': 'sync', 'job_id': 'saved-sync',
                   'payload': {'patient_offset': 200, 'patient_limit': 100}},
    }
    path = tmp_path / 'progress.private.json'
    nightly.save(path, state)
    store = MagicMock()
    store.job.return_value = {'status': 'completed', 'payload': {'source_report': {
        'patient_offset': 200, 'patients': 12, 'skipped': {'invalid': 1},
    }}}
    store.connection.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = {'n': 0}
    client = MagicMock()
    client.post.side_effect = AssertionError('The completed last page must not be resubmitted')
    monkeypatch.setattr(nightly, 'window', lambda now, *_: now + timedelta(minutes=1))
    monkeypatch.setattr(nightly.Settings, 'load', lambda: settings)
    monkeypatch.setattr(nightly, 'Store', lambda _: store)
    monkeypatch.setattr(nightly.httpx, 'Client', lambda **_: client)
    client.__enter__.return_value = client
    monkeypatch.setattr(nightly, 'inventory', lambda *_: [])
    monkeypatch.setattr('clinical_matcher.reuse.reuse_unchanged_facts', lambda *_: {})
    nightly.run(SimpleNamespace(inspect=False, output=tmp_path, start_hour=2, end_hour=4,
                                url=None, sync_page_size=10, max_cases=100, max_records=600))

    store.job.assert_called_once_with('saved-sync')
    client.post.assert_not_called()
    restored = json.loads(path.read_bytes())
    assert restored['sync_date'] == today and restored['active'] is None
    assert restored['sync_offset'] == 0 and restored['source_skipped'] == {'invalid': 3}
    assert json.loads((tmp_path / 'summary.json').read_bytes())['status'] == 'completed_with_partial'


def test_expired_build_does_not_open_index_or_call_provider(tmp_path, monkeypatch):
    def forbidden(*a, **k):raise AssertionError('Expired build must not start')
    monkeypatch.setattr(Engine, 'build', forbidden)
    with TestClient(create_app(replace(Settings(), database=tmp_path/'db'))) as client:
        assert client.post('/api/build', json={'stop_at': '2026-10-30T04:00:00'}).status_code == 422
        response = client.post('/api/build', json={'stop_at': (datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()})
        job = wait_job(client, response.json()['job_id'])
        assert job['status'] == 'completed' and job['payload']['paused']


def test_deadline_cancels_only_its_build_and_retains_saved_records(tmp_path, monkeypatch, make_fact):
    s = replace(Settings(), database=tmp_path/'db')
    st = Store(s)
    cid = put_case(st, s, make_fact, 'test', ['stable'])
    cancelled = []
    async def slow_build(self, *a, **k):
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.append(True)
    monkeypatch.setattr(Engine, 'build', slow_build)
    with TestClient(create_app(s)) as client:
        response = client.post('/api/build', json={'case_ids': [cid], 'stop_at':
            (datetime.now(timezone.utc)+timedelta(seconds=.3)).isoformat()})
        job = wait_job(client, response.json()['job_id'])
        assert job['payload']['paused'] and cancelled == [True]
        assert client.get('/api/healthz').json()['ok']
        assert st.get_extract(st.rows(cid)[0], s.fingerprint()).status == 'ready'


async def test_nightly_reuses_partial_without_reextracting_but_finishes_vectors(tmp_path, make_fact):
    s = replace(Settings(), database=tmp_path/'db')
    st = Store(s)
    cid = put_case(st, s, make_fact, 'test', ['stable'])
    row = st.rows(cid)[0]
    extraction = st.get_extract(row, s.fingerprint())
    extraction.status = 'partial'
    st.save_extract(row, extraction)
    e = Engine(s, st, OptimisticProvider())
    async def forbidden(*a):raise AssertionError('Partial result must be reused')
    e.extractor.extract = forbidden
    result = await e.build([cid], reuse_partial=True)
    assert result['partial'] == 1 and result['vectors'] > 0
    plan = nightly.inventory(st, s)
    assert plan[0]['counts'] == {'partial': 1}


def test_rebind_validates_full_input_and_new_parent(tmp_path):
    s = replace(Settings(), database=tmp_path/'db')
    st = Store(s)
    parent = summary()
    old = project_summary(parent)[0]
    fact = validate_fact({'field': 'post_transfer_condition', 'quote': '呼吸困难加重。',
        'raw_concept': '呼吸困难', 'concept': '呼吸困难', 'kind': 'symptom', 'state': 'unknown', 'polarity': 'unknown'}, old, segments(old, 7000)[0])
    extraction = ExtractedRecord(record_key=old.record_key, configuration=s.fingerprint(), facts=[fact], validation_version=VALIDATION_VERSION)
    st.import_rows([parent])
    st.save_extract(old, extraction)
    updated = summary(generated_at='2026-09-13 01:00:00')
    new = project_summary(updated)[0]
    assert old.content_hash != new.content_hash and same_input(old, new)
    rebound = rebind(old, new, extraction, s.fingerprint())
    assert rebound.facts[0].id == fact.id
    assert rebound.facts[0].evidence.source_content_hash == updated.content_hash
    changed = new.model_copy(deep=True)
    changed.fields['post_transfer_condition'] += '新出现发热。'
    with pytest.raises(ValueError, match='clinical_input_changed'):
        rebind(old, changed, extraction, s.fingerprint())
    changed = new.model_copy(deep=True)
    changed.metadata['segments'][0]['role'] = 'planned'
    assert not same_input(old, changed)
    st.import_rows([updated])
    result = reuse_unchanged_facts(st, s)
    assert result['inserted'] == 1
    assert st.get_extract(new, s.fingerprint()).facts[0].evidence.source_content_hash == updated.content_hash
    assert reuse_unchanged_facts(st, s) == {}


@pytest.mark.parametrize('old_version',['summary-projection-1','summary-projection-2','summary-projection-3'])
def test_projection_upgrade_reuses_only_exact_payload_and_rebinds_evidence(old_version):
    new = project_summary(summary())[0]
    old = new.model_copy(deep=True)
    old.metadata['parser_version'] = old_version
    old.content_hash = 'old'
    fact = validate_fact({'field': 'post_transfer_condition', 'quote': '呼吸困难加重。',
        'raw_concept': '呼吸困难', 'concept': '呼吸困难', 'kind': 'symptom',
        'state': 'unknown', 'polarity': 'unknown'}, old, segments(old, 7000)[0])
    configuration = Settings().fingerprint()
    extraction = ExtractedRecord(record_key=old.record_key, configuration=configuration,
        facts=[fact], validation_version=VALIDATION_VERSION)
    rebound = rebind(old, new, extraction, configuration)
    assert rebound.facts[0].evidence.content_hash == new.content_hash
    assert rebound.facts[0].evidence.source_content_hash == fact.evidence.source_content_hash
    for field, value in [('date', '2026-09-09'), ('source_start', new.metadata['segments'][0]['source_start'] + 1)]:
        changed = new.model_copy(deep=True)
        changed.metadata['segments'][0][field] = value
        with pytest.raises(ValueError, match='clinical_input_changed'):
            rebind(old, changed, extraction, configuration)


@pytest.mark.asyncio
async def test_projection_migration_import_rebind_and_vector_build_is_repeatable(tmp_path, monkeypatch):
    import clinical_matcher.summary as projection
    from clinical_matcher.vectors import QdrantIndex

    settings = replace(Settings(), database=tmp_path/'state', qdrant_path=tmp_path/'vectors')
    store = Store(settings)
    parent = summary()
    field = 'post_transfer_condition'
    quotes = ('呼吸困难加重。', '呼吸困难改善。', '呼吸困难缓解。')
    with monkeypatch.context() as legacy:
        legacy.setattr(projection, 'PARSER_VERSION', 'summary-projection-1')
        old_rows = projection.project_summary(parent)
        store.import_rows([parent])
        for row, quote in zip(old_rows, quotes, strict=True):
            fact = validate_fact(dict(field=field, quote=quote, concept='呼吸困难',
                raw_concept='呼吸困难', kind='symptom', state='unknown', polarity='unknown'), row, segments(row, 7000)[0])
            store.save_extract(row, ExtractedRecord(record_key=row.record_key,
                configuration=settings.fingerprint(), facts=[fact],
                validation_version=VALIDATION_VERSION))

    engine = Engine(settings, store, OptimisticProvider())

    extraction_calls = []

    async def forbid_extraction(*args, **kwargs):
        extraction_calls.append(True)
        raise AssertionError('An unchanged projection must not call extraction again')

    engine.extractor.extract = forbid_extraction
    case_id = old_rows[0].case_key
    assert (await engine.build([case_id], reuse_partial=True))['vectors'] == 3

    imported = store.import_rows([parent])
    assert imported['changed'] == 3
    assert reuse_unchanged_facts(store, settings) == {'inserted': 3}
    first = await engine.build([case_id], reuse_partial=True)
    assert first['ready'] == first['facts'] == first['vectors'] == 3

    for row in store.rows(case_id):
        extraction = store.get_extract(row, settings.fingerprint())
        evidence = extraction.facts[0].evidence
        assert row.metadata['parser_version'] == projection.PARSER_VERSION
        assert evidence.content_hash == row.content_hash
        assert parent.fields[evidence.field][evidence.source_start:evidence.source_end] == evidence.quote

    assert store.import_rows([parent])['unchanged'] == 3
    assert reuse_unchanged_facts(store, settings) == {}
    assert await engine.build([case_id], reuse_partial=True) == first
    index = QdrantIndex(settings)
    assert index.client.count(index.collection, exact=True).count == 3

    # A vector repair must not start extraction for other days in the case.
    missing = store.rows(case_id)[-1]
    with store.connection() as connection:
        connection.execute('DELETE FROM extracts WHERE record_key=%s AND content_hash=%s',
                           (missing.record_key, missing.content_hash))
    repaired = await engine.build([case_id], vectors_only=True)
    assert repaired['records'] == 3
    assert repaired['records_with_saved_facts'] == repaired['vectors'] == 2
    assert store.get_extract(missing, settings.fingerprint()) is None
    assert index.client.count(index.collection, exact=True).count == 2
    assert not extraction_calls


def test_v3_omission_metadata_does_not_force_reextracting_identical_retained_input():
    new=project_summary(summary())[0]
    old=new.model_copy(deep=True)
    old.metadata['parser_version']='summary-projection-2'
    old.content_hash='old'
    new.metadata['excluded_spans'].append({'field':'transfer_before_or_reason','start':0,'end':1,
        'reason':'合成的非输入背景排除记录'})
    assert same_input(old,new)
    quote='呼吸困难加重。'
    fact=validate_fact(dict(field='post_transfer_condition',quote=quote,concept='呼吸困难',
        raw_concept='呼吸困难',kind='symptom',state='unknown',polarity='unknown'),old,segments(old,7000)[0])
    config=Settings().fingerprint()
    rebound=rebind(old,new,ExtractedRecord(record_key=old.record_key,configuration=config,
        facts=[fact],validation_version=VALIDATION_VERSION),config)
    assert rebound.facts[0].evidence.content_hash==new.content_hash
    assert rebound.facts[0].evidence.quote==quote


def test_v3_cannot_reuse_when_an_omission_overlaps_retained_source():
    new=project_summary(summary())[0]
    old=new.model_copy(deep=True)
    old.metadata['parser_version']='summary-projection-2'
    span=new.metadata['segments'][0]
    new.metadata['excluded_spans'].append({'field':span['field'],'start':span['source_start'],
        'end':span['source_end'],'reason':'合成的互相矛盾来源范围'})
    assert not same_input(old,new)


def test_empty_extraction_does_not_complete_nightly_case():
    state = {'active': {'case_key':'c','version':'v'}, 'completed': {}, 'failures': {}}
    nightly.finish_build(state, {'status':'completed','payload':{'empty':1,'failed':0}})
    assert state['completed'] == {}
    assert state['failures'] == {'v':1}


@pytest.mark.asyncio
async def test_empty_legacy_ready_is_retried_and_kept_partial(tmp_path):
    from clinical_matcher.extract import Extractor

    settings = replace(Settings(), database=tmp_path/'state')
    store = Store(settings)
    parent = summary()
    store.import_rows([parent])
    row = project_summary(parent)[0]
    store.save_extract(row, ExtractedRecord(record_key=row.record_key,
        configuration=settings.fingerprint(), validation_version=VALIDATION_VERSION, facts=[]))

    class EmptyProvider:
        calls = 0

        async def chat(self, *args):
            self.calls += 1
            return {'facts': []}, 'test-double'

    provider = EmptyProvider()
    result = await Extractor(settings, provider, store).extract(row)
    assert provider.calls > 0
    assert result.status == 'partial' and not result.facts
    assert store.get_extract(row, settings.fingerprint()).status == 'partial'
