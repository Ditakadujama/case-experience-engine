from datetime import date, timedelta

import pytest

from clinical_matcher.summary import project_summary
from test_summary import summary


@pytest.mark.parametrize('offset',range(100))
def test_exam_date_cannot_relabel_following_undated_observation(offset):
    day=date(2025,12,20)+timedelta(days=offset)
    previous=day-timedelta(days=1)
    parent=summary(summary_through_date=str(day),
        post_transfer_condition=f'{day}：住院观察。',
        transfer_exam_results=f'转出时最近记录：\n{previous}检查提示异常。\n今日复查。没有明确日期的当前状态。')
    rows=project_summary(parent)
    assert any(str(row.archive_date)==str(previous) and '检查提示异常' in str(row.fields) for row in rows)
    assert all('今日复查' not in str(row.fields) and '没有明确日期的当前状态' not in str(row.fields) for row in rows)
    assert any(span['field']=='transfer_exam_results' and span['reason']=='未可靠定位检查日期'
        for span in rows[0].metadata['excluded_spans'])


def test_historical_date_inside_recent_section_cannot_move_current_findings_into_past():
    parent=summary(transfer_exam_results='转出时最近记录：\n2026-09-11检查。既往2024-01-08手术。\n目前呼吸困难。')
    rows=project_summary(parent)
    old=next(row for row in rows if row.archive_date==date(2024,1,8))
    assert '既往2024-01-08手术' in str(old.fields)
    assert all('目前呼吸困难' not in str(row.fields) for row in rows)
