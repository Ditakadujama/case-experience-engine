from datetime import date
from dataclasses import replace
import pytest
from fastapi.testclient import TestClient
from clinical_matcher.ingest import normalize_row, MySQLSource
from clinical_matcher.summary import project_summary
from clinical_matcher.models import ExtractedRecord
from clinical_matcher.extract import segments, validate_fact
from clinical_matcher.config import Settings, VALIDATION_VERSION
from clinical_matcher.store import Store
from clinical_matcher.app import create_app
from clinical_matcher.engine import Engine
from test_source import Connection


def summary(**values):
    return normalize_row({
        'id':'summary-1','patient_id':'patient-1','first_section_type':'转入原因',
        'summary_through_date':'2026-09-12','generation_status':'generated','generated_at':'2026-09-12 23:00:00',
        'transfer_before_or_reason':'既往脑梗死，因呼吸困难入科。',
        'post_transfer_condition':'2026-09-10：呼吸困难加重。\n2026-09-11：呼吸困难改善。\n2026-09-12：呼吸困难缓解。\n病情发展趋势：最终呼吸困难缓解。',
        'transfer_exam_results':'护理单首组生命体征：体温 37（2026-09-10 10:00）；心率 110（2026-09-11 10:00）。\n护理单末组生命体征：体温 36（2026-09-12 18:00）。\n重要检查结果：\n2026-09-12 PCT 0.1。',
        **values,
    })


def test_summary_projection_scopes_exam_and_preserves_all_source_offsets():
    parent=summary();rows=project_summary(parent)
    assert parent.source=='summary' and len(rows)==3
    for row in rows:
        assert row.input_kind=='summary_day'
        assert '病情发展趋势' not in str(row.fields)
        assert 'transfer_before_or_reason' not in row.fields
        for span in row.metadata['segments']:
            assert row.fields[span['field']][span['start']:span['end']]==parent.fields[span['field']][span['source_start']:span['source_end']]
    first=rows[0]
    assert '心率 110' not in str(first.fields) and 'PCT' not in str(first.fields) and '体温 36' not in str(first.fields)
    quote='呼吸困难加重。'
    fact=validate_fact({'field':'post_transfer_condition','quote':quote,'raw_concept':'呼吸困难','concept':'呼吸困难','kind':'symptom'},first,segments(first,7000)[0])
    ev=fact.evidence
    assert parent.fields[ev.field][ev.source_start:ev.source_end]==quote
    assert ev.source_content_hash==parent.content_hash and ev.source_record_key==parent.record_key
    assert fact.event_time.date()==date(2026,9,10) and fact.role=='current'


def test_cross_midnight_future_plan_and_ambiguous_clause():
    parent=summary(post_transfer_condition='2026-09-10：呼吸困难加重；09-11 01:55 行气管插管。\n2026-09-11：目前呼吸困难；拟2026-09-12行手术；2026-09-10至2026-09-12病情改善。\n2026-09-12：呼吸困难缓解。',transfer_exam_results='pH 7.35-7.45，没有检查日期。')
    rows=project_summary(parent)
    assert '气管插管' not in str(rows[0].fields)
    middle=next(r for r in rows if r.archive_date==date(2026,9,11))
    assert '气管插管' in str(middle.fields)
    assert '至2026-09-12病情改善' not in str(middle.fields)
    assert any(s['role']=='planned' for s in middle.metadata['segments'])
    assert all('transfer_exam_results' not in r.fields for r in rows)
    f=validate_fact({'field':'post_transfer_condition','quote':'拟2026-09-12行手术；','raw_concept':'手术','kind':'treatment','role':'current'},middle,segments(middle,7000)[0])
    assert f.role=='planned'


def test_reentry_counters_split_once_and_conflicts_block_certainty():
    text='2026-09-08：呼吸困难。\n2026-09-09：呼吸困难。\n2026-09-10：再次转入第2天，呼吸困难。\n2026-09-11：再次转入第3天，呼吸困难。\n2026-09-12：再次转入第4天，呼吸困难。'
    rows=project_summary(summary(post_transfer_condition=text,transfer_exam_results=''))
    assert len({r.case_key for r in rows})==2
    assert {r.metadata['episode_start'] for r in rows}=={'2026-09-08','2026-09-09'}
    assert not any(r.metadata['episode_ambiguous'] for r in rows)
    changed=project_summary(summary(post_transfer_condition=text.replace('第4天','第3天'),transfer_exam_results=''))
    assert len({r.case_key for r in changed})==2
    assert all(r.metadata['episode_ambiguous'] for r in changed)
    assert changed[0].metadata['episode_boundary_ranges']==[['2026-09-09','2026-09-10']]


def test_bad_dates_and_failed_generation_are_not_imported():
    with pytest.raises(ValueError,match='日期段'): project_summary(summary(post_transfer_condition='病情好转。'))
    with pytest.raises(ValueError,match='逆序'): project_summary(summary(post_transfer_condition='2026-09-11：好转\n2026-09-10：加重'))
    with pytest.raises(ValueError,match='晚于'): project_summary(summary(post_transfer_condition='2026-09-13：呼吸困难。'))
    with pytest.raises(ValueError,match='生成状态'): summary(generation_status='failed')


def test_relative_date_does_not_use_summary_cutoff():
    rows=project_summary(summary(post_transfer_condition='2026-09-11：昨日呼吸困难；今日好转。\n2026-09-12：呼吸困难缓解。',transfer_exam_results=''))
    assert rows[0].archive_date==date(2026,9,10)
    assert '昨日呼吸困难' in str(rows[0].fields)


def test_summary_import_versions_replace_active_days_atomically(tmp_path):
    st=Store(tmp_path/'summary');old=summary();counts=st.import_rows([old]);before=st.rows()
    assert counts['source_rows']==1 and counts['rows']==3
    assert st.import_rows([old])['unchanged']==3
    new=summary(post_transfer_condition='2026-09-11：呼吸困难加重。\n2026-09-12：呼吸困难持续。',transfer_exam_results='',generated_at='2026-09-13 01:00:00')
    st.import_rows([new]);assert len(st.rows())==2
    with st.connection() as c:
        assert c.execute('SELECT payload FROM record_versions WHERE record_key=%s AND content_hash=%s',(old.record_key,old.content_hash)).fetchone()
        assert c.execute('SELECT payload FROM record_versions WHERE record_key=%s AND content_hash=%s',(before[0].record_key,before[0].content_hash)).fetchone()
    assert st.import_rows([old])['stale_snapshots']==1
    assert len(st.rows())==2
    broken=summary(id='bad',patient_id='bad',post_transfer_condition='没有日期')
    with pytest.raises(ValueError):st.import_rows([summary(id='ok',patient_id='ok'),broken])
    assert len(st.rows())==2


def test_append_versions_share_head_without_duplicating_patient(tmp_path):
    st=Store(tmp_path/'summary');st.import_rows([summary()])
    st.import_rows([summary(id='summary-next',generated_at='2026-09-13 00:00:00')])
    assert len(st.rows())==3 and len(st.cases('unused'))==1
    assert all(r.metadata['source_record_key']==summary(id='summary-next').record_key for r in st.rows())


def test_read_only_mysql_uses_summary_date_and_imported_status(monkeypatch):
    raw={'id':'s','patient_id':'p','summary_through_date':'2026-09-12','post_transfer_condition':'2026-09-12：呼吸困难。'}
    source=MySQLSource(Settings());connections=[]
    def connect():
        c=Connection([raw]);connections.append(c);return c
    monkeypatch.setattr(source,'connect',connect)
    assert source.profile()['input_kind']=='summary'
    assert source.read()[0].input_kind=='summary'
    assert all(c.closed and c.rolled_back for c in connections)
    assert 'MAX(`summary_through_date`)' in connections[1].commands[2][0]


def test_http_cutoff_and_source_evidence_remain_scoped(tmp_path):
    s=replace(Settings(),database=tmp_path/'db');app=create_app(s)
    with TestClient(app) as client:
        st=app.state.store;parent=summary();st.import_rows([parent]);row=st.rows()[0]
        r=client.get('/api/cases/'+row.case_key,params={'cutoff':'2026-09-10'}).json()
        assert len(r['records'])==1 and '回顾性' in r['warnings'][0]
        evidence=client.get('/api/evidence/'+row.record_key,params={'content_hash':row.content_hash}).json()
        assert 'PCT' not in str(evidence['fields']) and evidence['source_content_hash']==parent.content_hash
        assert evidence['summary_through_date']=='2026-09-12'


def test_engine_cutoff_removes_later_summary_facts_and_snapshot_is_fixed(tmp_path):
    s=replace(Settings(),database=tmp_path/'db');st=Store(s);parent=summary();st.import_rows([parent]);rows=st.rows()
    for row in rows:
        span=next(p for p in row.metadata['segments'] if p['field']=='post_transfer_condition')
        quote=row.fields[span['field']][span['start']:span['end']]
        fact=validate_fact({'field':span['field'],'quote':quote,'raw_concept':'呼吸困难','kind':'symptom'},row,segments(row,7000)[0])
        st.save_extract(row,ExtractedRecord(record_key=row.record_key,configuration=s.fingerprint(),facts=[fact],validation_version=VALIDATION_VERSION))
    case=Engine(s,st).load_cases(rows[0].case_key,date(2026,9,10))[rows[0].case_key]
    assert len(case['rows'])==len(case['facts'])==1
    result=st.save_result({'request':{'case_id':rows[0].case_key,'cutoff':'2026-09-10'},'query_label':'测试',
                          'query_facts':[f.model_dump(mode='json') for f in case['facts']], 'query_records':case['records'],
                          'time_scope':'retrospective','scope':'回顾性截取'})
    before=st.result_query(result)
    st.import_rows([summary(post_transfer_condition='2026-09-12：完全不同的后续描述。',generated_at='2026-09-13 01:00:00')])
    assert st.result_query(result)==before


def test_segment_anchor_is_valid_time_basis_without_fabricating_quote():
    row=project_summary(summary())[0];group=segments(row,7000)[0]
    f=validate_fact({'field':'post_transfer_condition','quote':'呼吸困难加重。','raw_concept':'呼吸困难','kind':'symptom',
                     'time_text':'2026-09-10','event_time':'2026-09-10T00:00:00','site':None,'unit':None},row,group)
    assert f.time_basis=='segment_anchor' and f.time_text=='' and f.time_precision=='day'
    with pytest.raises(ValueError,match='时间表达'):
        validate_fact({'field':'post_transfer_condition','quote':'呼吸困难加重。','raw_concept':'呼吸困难','kind':'symptom',
                       'time_text':'2026-09-12','event_time':'2026-09-12T00:00:00'},row,group)


def test_same_sentence_multiple_dates_is_quarantined_before_cutoff():
    rows=project_summary(summary(post_transfer_condition='2026-09-10：呼吸困难；2026-09-10困难，2026-09-12缓解。\n2026-09-12：好转。',transfer_exam_results=''))
    assert '2026-09-12缓解' not in str(rows[0].fields)
    assert rows[0].metadata['temporal_ambiguous']


async def test_uncertain_summary_boundaries_override_optimistic_reviewer(tmp_path):
    from clinical_matcher.models import SearchRequest
    from test_engine import OptimisticProvider
    s=replace(Settings(),database=tmp_path/'db');st=Store(s)
    query=summary(id='query',patient_id='query',post_transfer_condition='2026-09-10：呼吸衰竭加重。\n2026-09-11：呼吸衰竭改善。',transfer_exam_results='')
    other=summary(id='other',patient_id='other',post_transfer_condition='2026-09-10：呼吸衰竭加重；再次转入，时间不详。\n2026-09-11：呼吸衰竭改善。',transfer_exam_results='')
    st.import_rows([query,other]);rows=st.rows()
    for row in rows:
        quote='呼吸衰竭加重。' if row.archive_date.day==10 else '呼吸衰竭改善。'
        if quote not in row.fields['post_transfer_condition']:quote=quote.replace('。','；')
        f=validate_fact({'field':'post_transfer_condition','quote':quote,'raw_concept':'呼吸衰竭','concept':'呼吸衰竭',
                        'kind':'organ_state','state':'worsening' if row.archive_date.day==10 else 'improving','laterality':'na'},row,segments(row,7000)[0])
        st.save_extract(row,ExtractedRecord(record_key=row.record_key,configuration=s.fingerprint(),facts=[f],validation_version=VALIDATION_VERSION))
    qid=next(r.case_key for r in rows if r.patient_id=='query')
    result=await Engine(s,st,OptimisticProvider()).search(SearchRequest(case_id=qid,cutoff='2026-09-11',focus=['呼吸衰竭']))
    assert len(result['candidates'])==1
    assert result['candidates'][0]['alignment']['coverage']==1
    assert result['candidates'][0]['review']['decision']=='supported'
    assert result['candidates'][0]['group']!='strict'


def test_batch_fact_loading_uses_loaded_snapshot_during_source_update(tmp_path):
    s=replace(Settings(),database=tmp_path/'db');st=Store(s);st.import_rows([summary()]);old=st.rows()
    first=old[0];quote='呼吸困难加重。'
    f=validate_fact({'field':'post_transfer_condition','quote':quote,'raw_concept':'呼吸困难','kind':'symptom'},first,segments(first,7000)[0])
    st.save_extract(first,ExtractedRecord(record_key=first.record_key,configuration=s.fingerprint(),facts=[f],validation_version=VALIDATION_VERSION))
    st.import_rows([summary(post_transfer_condition='2026-09-10：完全不同的记录。\n2026-09-12：不同结局。',generated_at='2026-09-13 00:00:00')])
    loaded=st.get_extracts(old,s.fingerprint())
    assert loaded[first.record_key].facts[0].evidence.content_hash==first.content_hash
    assert loaded[first.record_key].facts[0].evidence.quote==quote


def test_configured_mysql_source_excludes_legacy_csv_snapshots(tmp_path):
    s=replace(Settings(),database=tmp_path/'db',source_db_name='chat_history02',source_table='icu_disease_summary')
    st=Store(s)
    legacy=summary()
    mysql=normalize_row({'id':'mysql-summary','patient_id':'mysql-patient','summary_through_date':'2026-09-12',
                         'generation_status':'imported','post_transfer_condition':'2026-09-12：呼吸困难。',
                         'transfer_before_or_reason':'','transfer_exam_results':''},'mysql:chat_history02.icu_disease_summary')
    st.import_rows([legacy,mysql])
    active=st.rows(sources=s.active_sources())
    assert active and all(r.source=='mysql:chat_history02.icu_disease_summary:summary' for r in active)
    assert len(st.cases(s.fingerprint(),s.active_sources()))==1
