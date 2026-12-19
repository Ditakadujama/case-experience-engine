"""Relative words date a clause only when they lead it and are not comparisons."""
from datetime import date

from clinical_matcher.summary import project_summary
from test_summary import summary


def test_comparison_baseline_keeps_the_section_day():
    parent = summary(post_transfer_condition=(
        '2026-09-10：hs-CRP 192.62mg/L较前日升高。\n'
        '2026-09-11：hs-CRP 199.95mg/L较前日升高。\n'
        '2026-09-12：hs-CRP 193.28mg/L较前日下降，纤维蛋白原10.73g/L（高）。\n'
        '病情发展趋势：指标好转。'))
    rows = project_summary(parent)
    by_day = {row.archive_date: str(row.fields.get('post_transfer_condition', '')) for row in rows}
    assert '193.28' in by_day[date(2026, 9, 12)]
    assert '10.73' in by_day[date(2026, 9, 12)]
    assert all('193.28' not in text for day, text in by_day.items() if day != date(2026, 9, 12))
    assert '192.62' in by_day[date(2026, 9, 10)]


def test_dose_baseline_does_not_move_the_day():
    parent = summary(post_transfer_condition=(
        '2026-09-11：去甲肾上腺素由前日14μg/min减至7μg/min。\n'
        '2026-09-12：呼吸困难缓解。'))
    rows = project_summary(parent)
    by_day = {row.archive_date: str(row.fields.get('post_transfer_condition', '')) for row in rows}
    assert '14μg/min' in by_day[date(2026, 9, 11)]
    assert '7μg/min' in by_day[date(2026, 9, 11)]


def test_leading_relative_word_shifts_one_day():
    parent = summary(post_transfer_condition=(
        '2026-09-11：昨日行气管切开。\n'
        '2026-09-12：呼吸困难缓解。'))
    rows = project_summary(parent)
    by_day = {row.archive_date: str(row.fields.get('post_transfer_condition', '')) for row in rows}
    assert '昨日行气管切开' in by_day[date(2026, 9, 10)]


def test_ambiguous_relative_metric_is_not_silently_redated():
    parent = summary(post_transfer_condition=(
        '2026-09-11：肾功能恶化，昨日尿量3050ml。\n'
        '2026-09-12：呼吸困难缓解。'))
    rows = project_summary(parent)
    assert all('昨日尿量' not in str(row.fields) for row in rows)
    assert any(item['reason'] == '相对日期归属不唯一'
               for row in rows for item in row.metadata.get('excluded_spans', []))
