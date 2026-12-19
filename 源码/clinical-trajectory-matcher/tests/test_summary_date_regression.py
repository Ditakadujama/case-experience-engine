"""Historical-date counterexamples; no database or model calls."""
from datetime import date, timedelta

import pytest

from clinical_matcher.ingest import normalize_row
from clinical_matcher.summary import PARSER_VERSION, project_summary


@pytest.mark.parametrize('offset', range(100))
def test_explicit_date_never_changes_following_clause_heading(offset):
    heading = date(2025, 12, 20) + timedelta(days=offset)
    previous = heading - timedelta(days=1)
    row = normalize_row(dict(
        id='synthetic', patient_id='synthetic', summary_through_date=str(heading),
        post_transfer_condition=f'{heading}：{previous}检查。今日复查。昨日复查。拟明日治疗。',
    ))
    projected = project_summary(row)
    text_by_day = {r.archive_date: r.fields['post_transfer_condition'] for r in projected}
    assert '今日复查' in text_by_day[heading]
    assert '今日复查' not in text_by_day[previous]
    assert '昨日复查' in text_by_day[previous]
    assert '拟明日治疗' in text_by_day[heading]
    assert all(r.metadata['parser_version'] == PARSER_VERSION for r in projected)
    for record in projected:
        for span in record.metadata['segments']:
            assert record.fields[span['field']][span['start']:span['end']] == row.fields[span['field']][span['source_start']:span['source_end']]
