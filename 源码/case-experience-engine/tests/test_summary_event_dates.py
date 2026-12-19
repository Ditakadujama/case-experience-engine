from datetime import date,datetime,timedelta

import pytest

from case_experience.summary_source import parse_summary,ZONE
from case_experience.temporal import split


@pytest.mark.parametrize('offset',range(100))
def test_evidence_timeline_uses_each_clauses_date(offset):
    day=date(2025,12,20)+timedelta(days=offset);previous=day-timedelta(days=1)
    text=f'{day}：{previous}检查。今日复查。昨日血压下降。'
    timeline=parse_summary(dict(id='synthetic',patient_id='synthetic',summary_through_date=day,
        generated_at=datetime(2026,6,1),post_transfer_condition=text))
    past,future=split(timeline,datetime.combine(previous,datetime.min.time(),ZONE),allow_retrospective=True)
    assert any('今日复查' in e.text for e in future)
    assert all('今日复查' not in e.text for e in past)
    assert any('昨日血压下降' in e.text for e in past)
    for event in timeline.events:
        assert event.text in text
        assert all(r.quote in text for r in event.source_refs)


def test_explicit_future_event_and_ambiguous_date_do_not_enter_past():
    text='2026-01-01：2026-01-02检查确诊。今日发热。2026-01-01至2026-01-02好转。'
    timeline=parse_summary(dict(id='synthetic',patient_id='synthetic',summary_through_date=date(2026,1,2),
        generated_at=datetime(2026,2,1),post_transfer_condition=text))
    past,future=split(timeline,datetime(2026,1,1,tzinfo=ZONE),True)
    assert all('检查确诊' not in e.text for e in past)
    assert any('检查确诊' in e.text for e in future)
    assert any(r['reason']=='ambiguous_event_date' for r in timeline.source_exclusions)


def _events(text,cutoff=date(2026,10,19)):
    timeline=parse_summary(dict(id='synthetic',patient_id='synthetic',summary_through_date=cutoff,
        generated_at=datetime(2026,10,20),post_transfer_condition=text))
    return timeline


def test_comparison_baseline_does_not_move_the_clause():
    # Regression: "较前日下降" states a baseline, not the day of the observation.
    text=('2026-10-14：患者中昏迷，hs-CRP 192.62mg/L较前日升高，纤维蛋白原8.87g/L（高）。\n'
          '2026-10-15：患者中昏迷，hs-CRP 199.95mg/L较前日升高。\n'
          '2026-10-16：患者中昏迷，hs-CRP 193.28mg/L较前日下降，纤维蛋白原10.73g/L（高）。')
    got={(e.text.strip(),e.occurred_at.date()) for e in _events(text).events}
    assert ('患者中昏迷，hs-CRP 192.62mg/L较前日升高，纤维蛋白原8.87g/L（高）。',date(2026,10,14)) in got
    assert ('患者中昏迷，hs-CRP 193.28mg/L较前日下降，纤维蛋白原10.73g/L（高）。',date(2026,10,16)) in got
    assert {(day) for _,day in got}=={date(2026,10,14),date(2026,10,15),date(2026,10,16)}


def test_dose_baseline_from_previous_day_keeps_section_date():
    text='2026-10-16：去甲肾上腺素由前日14μg/min减至7μg/min，心率78次/分。'
    [event]=_events(text).events
    assert event.occurred_at.date()==date(2026,10,16)


def test_leading_relative_words_keep_their_offset():
    text='2026-10-16：昨日行气管切开。\n2026-10-17：前天拔除引流管。'
    got={(e.text.strip(),e.occurred_at.date()) for e in _events(text).events}
    assert ('昨日行气管切开。',date(2026,10,15)) in got
    assert ('前天拔除引流管。',date(2026,10,15)) in got


def test_bare_previous_day_word_is_excluded_not_shifted():
    text=('2026-10-16：患者前日出现发热，今日体温正常。\n'
          '2026-10-17：体温37.0℃，心率88次/分。')
    timeline=_events(text)
    assert [e.occurred_at.date() for e in timeline.events]==[date(2026,10,17)]
    assert any(r['reason'] in {'ambiguous_relative_date','ambiguous_event_date'} for r in timeline.source_exclusions)


def test_mid_clause_relative_metric_is_not_silently_redated():
    # Only part of the clause ("昨日尿量") belongs to the earlier day; the clause
    # itself must not move the whole day backwards.
    text=('2026-10-16：肾功能较前恶化，肌酐182μmol/L，昨日尿量3050ml。\n'
          '2026-10-17：肌酐170μmol/L，心率90次/分。')
    timeline=_events(text)
    assert [e.occurred_at.date() for e in timeline.events]==[date(2026,10,17)]
    assert any(r['reason']=='ambiguous_relative_date' for r in timeline.source_exclusions)

