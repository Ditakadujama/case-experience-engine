import pytest
from clinical_matcher.ingest import normalize_row, identifier
from clinical_matcher.extract import segments, validate_fact
from clinical_matcher.store import Store


def row(text='左下肢无力，较前加重。'):
    return normalize_row({'id':'1','patient_id':'synthetic-test','archive_date':'2026-01-01','progress_record':text})


def test_import_atomic_idempotent_and_versioned(tmp_path):
    store=Store(tmp_path/'db.sqlite3');a=row();b=row('左下肢无力有所改善。')
    with pytest.raises(ValueError):store.import_rows([a,b])
    assert store.rows()==[]
    assert store.import_rows([a])['added']==1
    assert store.import_rows([a])['unchanged']==1
    assert store.import_rows([b])['changed']==1
    with store.connection() as c:assert c.execute('SELECT COUNT(*) FROM record_versions').fetchone()[0]==2


def test_long_fields_are_not_truncated():
    r=row('左下肢无力。'*1500);groups=segments(r,1000)
    covered=set()
    for group in groups:
        for p in group:covered.update(range(p['start'],p['start']+len(p['text'])))
    assert covered==set(range(len(r.fields['progress_record'])))


def test_relation_quote_and_time_validation():
    r=row();g=segments(r,1000)[0]
    item={'field':'progress_record','concept':'无力','raw_concept':'无力','kind':'symptom','site':'下肢','raw_site':'左下肢','laterality':'left','quote':r.fields['progress_record'],'state':'worsening'}
    f=validate_fact(item,r,g)
    assert r.fields[f.evidence.field][f.evidence.start:f.evidence.end]==f.evidence.quote
    with pytest.raises(ValueError):validate_fact({**item,'quote':'右下肢无力。'},r,g)
    with pytest.raises(ValueError):validate_fact({**item,'raw_site':'上肢'},r,g)
    future=row('2026-01-02 左下肢无力。')
    with pytest.raises(ValueError):validate_fact({**item,'quote':future.fields['progress_record'],'time_text':'2026-01-02','event_time':'2026-01-02T00:00:00'},future,segments(future,1000)[0])


def test_ambiguous_cross_midnight_times_stay_unknown():
    r=row('09:48→01:00 左下肢无力。')
    f=validate_fact({'field':'progress_record','concept':'无力','raw_concept':'无力','kind':'symptom','quote':r.fields['progress_record'],'time_text':'01:00','event_time':'2026-01-01T01:00:00'},r,segments(r,1000)[0])
    assert f.event_time is None and f.time_precision=='unknown'


def test_range_and_planned_treatment_cannot_become_observed_trend():
    r=row('血压最低80，最高120。拟行气管插管。');g=segments(r,1000)[0]
    with pytest.raises(ValueError,match='极值'):
        validate_fact({'field':'progress_record','concept':'血压','raw_concept':'血压','kind':'lab','quote':'血压最低80，最高120。','measure_type':'range','state':'improving'},r,g)
    with pytest.raises(ValueError,match='计划'):
        validate_fact({'field':'progress_record','concept':'气管插管','raw_concept':'气管插管','kind':'treatment','quote':'拟行气管插管。','role':'current'},r,g)


def test_clock_elsewhere_in_field_cannot_order_a_fact():
    r=row('09:00 记录其他事项。左下肢无力。')
    f=validate_fact({'field':'progress_record','concept':'无力','raw_concept':'无力','kind':'symptom','quote':'左下肢无力。','time_text':'09:00','event_time':'2026-01-01T09:00:00'},r,segments(r,1000)[0])
    assert f.event_time is None and f.time_precision=='unknown'


@pytest.mark.parametrize('name',['x;DROP TABLE x','schema.table','x`','1table'])
def test_sql_identifiers_are_rejected(name):
    with pytest.raises(ValueError):identifier(name)
