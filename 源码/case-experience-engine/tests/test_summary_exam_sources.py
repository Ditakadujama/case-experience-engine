from datetime import date, datetime

import pytest

from case_experience.config import Settings
from case_experience.summary_source import SummarySource, parse_summary, ZONE
from case_experience.temporal import split


def record(exam):
    return dict(id='SYNTHETIC_EXAM', patient_id='SYNTHETIC_EXAM',
        summary_through_date=date(2026, 1, 10), generated_at=datetime(2026, 2, 1),
        post_transfer_condition='2026-01-10：今日状态平稳。', transfer_exam_results=exam)


def test_dated_exam_before_course_is_available_at_its_event_date_only_retrospectively():
    row=record('2026-01-08检查提示肺部感染。未注明日期的复查。2026-01-09检查提示改善。')
    timeline=parse_summary(row)
    past,future=split(timeline,datetime(2026,1,8,tzinfo=ZONE),allow_retrospective=True)
    assert [e.text for e in past]==['2026-01-08检查提示肺部感染。']
    assert all('未注明日期' not in e.text for e in timeline.events)
    assert any('2026-01-09检查提示改善' in e.text for e in future)
    assert all(e.available_at>e.occurred_at for e in past)
    for event in timeline.events:
        for ref in event.source_refs:
            assert row[ref.field][ref.source_start:ref.source_end]==ref.quote
    assert any(item['reason']=='exam_date_unknown' for item in timeline.source_exclusions)


@pytest.mark.parametrize('exam',[
    '2026-01-08至2026-01-09检查变化不明确。',
    '2026-01-12检查确诊感染。',
    '拟于2026-01-08复查胸部影像。',
    '2026-02-30检查提示异常。',
    '2026-01-08昨日检查，今日复查。',
])
def test_uncertain_future_or_planned_exam_does_not_enter_observed_state(exam):
    timeline=parse_summary(record(exam))
    assert not any(ref.field=='transfer_exam_results' for event in timeline.events for ref in event.source_refs)
    assert timeline.source_exclusions


def test_existing_course_reference_ids_do_not_change_when_exam_is_added():
    before=parse_summary(record('无日期检查'))
    after=parse_summary(record('2026-01-08检查提示肺部感染。'))
    assert [e.event_id for e in before.events]==[
        e.event_id for e in after.events if e.source_refs[0].field=='post_transfer_condition']


@pytest.mark.asyncio
async def test_normal_context_can_load_earlier_exam_day_without_later_course(tmp_path):
    source=SummarySource(Settings(mode='live',source_kind='icu_summary',source_db_name='synthetic'))
    async def get(patient):
        return parse_summary(record('2026-01-08检查提示肺部感染。2026-01-09复查改善。'))
    source.get=get
    result=await source.context('SYNTHETIC_EXAM','2026-01-08T00:00:00+08:00')
    current=result['current_patient_key_context']
    assert '肺部感染' in current['patient_summary']
    assert '改善' not in current['patient_summary'] and '状态平稳' not in current['recent_course']
    assert result['analysis_scope']=='retrospective_summary'
