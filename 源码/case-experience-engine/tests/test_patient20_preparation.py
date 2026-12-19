"""Check the research preprocessor's temporal isolation and fact preservation."""
import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location('prepare_patient20', Path(__file__).resolve().parents[1]/'scripts'/'prepare_patient20.py')
prep = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prep)


def row(day, text, rid=1):
    return {'id':rid,'patient_id':'QUERY_TEST','visit_date':day,'operation_record':text,
            'patient_info':'姓名：测试姓名，性别：男，年龄：60岁',
            'monitor':'00:00 120,01:00 130','checkout':'pH 7.2',
            'inspection_visit':'','doctor_advice':'','examine':''}


def test_all_document_categories_have_separate_boundaries():
    text = ('病程记录-2026/01/01 10:00:00日常病程记录:当前异常。\n'
            '出院记录-2026/01/05 10:00:00出院记录:隐藏结局。')
    parts,unparsed = prep.parse_headers(text,{'日常病程记录','出院记录'})
    assert not unparsed
    assert len(parts)==2 and '隐藏结局' not in parts[0]['body']


def test_missing_header_separators_are_recovered_with_existing_title():
    parts,unparsed = prep.parse_headers('病程记录2026/05/04 12:23:00抢救记录氧合下降，已处理。',{'抢救记录'})
    assert not unparsed and parts[0]['title']=='抢救记录'
    assert parts[0]['body']=='氧合下降，已处理。'


def test_later_versions_never_backfill_earlier_input():
    rows=[row('2026-01-01','病程记录-2026/01/01 10:00:00日常病程记录:早期事实。'),
          row('2026-01-05','病程记录-2026/01/01 10:00:00日常病程记录:早期事实。\n病程记录-2026/01/01 10:00:00日常病程记录:后来新增的结局。',2)]
    patient=prep.prepare_patient(rows,'TEST',{'日常病程记录'},'source')
    visible,hidden=prep.candidate_split(patient)
    assert '后来新增的结局' not in str(visible)
    assert '后来新增的结局' in str(hidden)
    assert patient['stats']['document_keys_with_multiple_versions']==1


def test_late_export_row_delays_information_proxy():
    patient=prep.prepare_patient([row('2026-01-05','病程记录-2026/01/01 10:00:00日常病程记录:事实。')],
                                 'TEST',{'日常病程记录'},'source')
    assert patient['documents'][0]['availability_proxy']==prep.day_end('2026-01-05').isoformat()


def test_future_result_is_preserved_in_quarantine_and_absent_from_input():
    text=('病程记录-2026/01/01 10:00:00日常病程记录:当前循环不稳定。\n'
          '病程记录-2026/01/01 10:00:00日常病程记录:2026-01-06检查确诊某结果。')
    patient=prep.prepare_patient([row('2026-01-01',text)],'TEST',{'日常病程记录'},'source')
    visible,_=prep.candidate_split(patient)
    assert '确诊某结果' not in str(visible)
    assert '确诊某结果' in str(patient['quarantined_fragments'])
    assert '当前循环不稳定' in str(visible)


def test_narrative_measurements_and_unlabelled_doses_are_retained():
    text=('病程记录-2026/01/01 10:00:00日常病程记录:乳酸由5降至2 mmol/L，血压改善。\n'
          '病程记录-2026/01/01 10:00:00日常病程记录:1.5。')
    patient=prep.prepare_patient([row('2026-01-01',text)],'TEST',{'日常病程记录'},'source')
    body=patient['documents'][0]['text']
    assert '乳酸由5降至2 mmol/L' in body and '1.5' in body
    assert '00:00 120' not in str(patient['documents'])


def test_short_dates_are_marked_as_year_ambiguous():
    assert prep.future_date_basis('11-23 01:30发生事件',prep.day_end('2026-01-01')).startswith('short_date_year_unresolved')


def test_discharge_summary_is_never_used_as_current_input():
    text=('病程记录-2026/01/01 10:00:00日常病程记录:当前病情。\n'
          '出院记录-2026/01/01 11:00:00出院记录:经过治疗后来恢复。')
    patient=prep.prepare_patient([row('2026-01-01',text)],'TEST',{'日常病程记录','出院记录'},'source')
    visible,hidden=prep.candidate_split(patient)
    assert '后来恢复' not in str(visible) and '后来恢复' in str(hidden)


def test_replacement_keeps_other_patients_ids_stable():
    old=[{'query_patient_id':'A','study_id':'P01'},
         {'query_patient_id':'B','study_id':'P02'},
         {'query_patient_id':'C','study_id':'P03'}]
    result=prep.assign_study_ids(['A','C','NEW'],old)
    assert result=={'A':'P01','C':'P03','NEW':'P02'}
