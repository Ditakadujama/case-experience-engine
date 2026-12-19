"""Measure how the relative-date fix changes summary event dates on frozen timelines.

The old rule moved any clause containing 前日/前天 back two days, including
comparison baselines such as "hs-CRP 193.28mg/L较前日下降". The new rule keeps
the section date for comparisons and only honours a clause-leading 昨日/昨天/前天.
Both rules are replayed here against the same frozen snapshot so the change is
auditable without re-reading patient text from the database.
"""
import argparse
from collections import Counter
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path('/data/.ce-remediation-20261111/candidate-datefix-summarydates-v1/src')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from case_experience import summary_dates as fixed  # noqa: E402

HEAD = re.compile(r'(?m)^[ \t]*(\d{4}-\d{2}-\d{2})[ \t]*[：:]')
TREND = re.compile(r'(?m)^\s*(?:病情发展趋势|病情总体趋势|总体病情趋势)[：:]?')
RELATIVE = re.compile(r'昨日|昨天|前日|前天')


def old_dated_sections(text, start, end, heading, cutoff):
    spans = []
    for clause in re.finditer(r'[^；。\n]+[；。\n]?', text[start:end]):
        a, b = start + clause.start(), start + clause.end()
        body = clause[0]
        if not body.strip():
            continue
        full = set(fixed.FULL.findall(body))
        short = set(fixed.SHORT.findall(body))
        relative = bool(RELATIVE.search(body))
        if len(full) > 1 or len(short) > 1 or (relative and re.search(r'今日|今天|目前', body)):
            continue
        try:
            explicit = date.fromisoformat(next(iter(full))) if full else None
            if short and not explicit:
                candidates = []
                for year in (heading.year - 1, heading.year, heading.year + 1):
                    try:
                        candidates.append(date.fromisoformat(f'{year}-{next(iter(short))}'))
                    except ValueError:
                        pass
                explicit = min(candidates, key=lambda d: abs((d - heading).days)) if candidates else None
            if short and explicit is None:
                raise ValueError()
        except ValueError:
            continue
        day = explicit or heading
        if explicit and explicit != heading and fixed.PLAN.search(body):
            day = heading
        elif day > cutoff:
            continue
        if not explicit:
            if re.search(r'前日|前天', body):
                day -= timedelta(days=2)
            elif relative:
                day -= timedelta(days=1)
        if spans and spans[-1]['date'] == day and spans[-1]['end'] == a:
            spans[-1]['end'] = b
        else:
            spans.append({'date': day, 'start': a, 'end': b})
    return spans


def sections(text, cutoff, function):
    match = TREND.search(text)
    if match:
        text = text[:match.start()]
    heads = list(HEAD.finditer(text))
    rows = []
    for index, head in enumerate(heads):
        day = date.fromisoformat(head[1])
        if day > cutoff:
            continue
        end = heads[index + 1].start() if index + 1 < len(heads) else len(text)
        for span in function(text, head.end(), end, day, cutoff):
            rows.append({'start': span['start'], 'end': span['end'],
                         'date': span['date'], 'heading': day})
    return rows


def summarize(timelines):
    totals = Counter()
    per_case = {}
    samples = []
    for timeline in timelines:
        row = timeline['raw_source_snapshot']
        text = row.get('post_transfer_condition') or ''
        cutoff = date.fromisoformat(str(row['summary_through_date'])[:10])
        old = sections(text, cutoff, old_dated_sections)
        new = sections(text, cutoff, lambda *args: fixed.dated_sections(*args)[0])
        old_wrong = sum(1 for item in old if item['date'] != item['heading'])
        new_wrong = sum(1 for item in new if item['date'] != item['heading'])
        changed = 0
        new_by_span = {(item['start'], item['end']): item['date'] for item in new}
        for item in old:
            key = (item['start'], item['end'])
            if key in new_by_span and new_by_span[key] != item['date']:
                changed += 1
                if len(samples) < 25:
                    samples.append({'case_id': timeline['case_id'],
                                    'section_start': item['start'], 'heading_date': str(item['heading']),
                                    'old_date': str(item['date']), 'new_date': str(new_by_span[key])})
        entry = {'sections_old': len(old), 'sections_new': len(new),
                 'old_dated_off_heading': old_wrong, 'new_dated_off_heading': new_wrong,
                 'spans_redated': changed}
        per_case[timeline['case_id']] = entry
        for key in ('sections_old', 'sections_new', 'old_dated_off_heading',
                    'new_dated_off_heading', 'spans_redated'):
            totals[key] += entry[key]
    return dict(totals), per_case, samples


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True, help='replay directory')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    dump = next(path for path in args.run.glob('traces/*/raw_timelines.json'))
    timelines = json.loads(dump.read_text(encoding='utf-8'))
    totals, per_case, samples = summarize(timelines)
    report = {
        'status': 'FINISHED',
        'run': str(args.run),
        'raw_timelines_sha256': hashlib.sha256(dump.read_bytes()).hexdigest(),
        'timelines': len(timelines),
        'old_rule': '前日/前天 anywhere in the clause -> date minus two days',
        'new_rule': ('comparison baselines (较/比/由/自 + 前日/昨日/前天) are not event dates; '
                     'only a clause-leading 昨日/昨天/前天 shifts the date; other relative words '
                     'are excluded as ambiguous_relative_date'),
        'totals': totals,
        'per_case': per_case,
        'redated_samples': samples,
        'scope': 'post_transfer_condition sections of the frozen timelines; no patient text stored',
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps({'status': 'FINISHED', 'timelines': len(timelines), 'totals': totals},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
