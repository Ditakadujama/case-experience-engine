"""Date cumulative-summary clauses without inheriting a previous clause's date."""
from datetime import date, timedelta
import re

FULL = re.compile(r'(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)')
SHORT = re.compile(r'(?<![\d.])(\d{2}-\d{2})[ T]+\d{1,2}:\d{2}(?!\d)')
PLAN = re.compile(r'拟|计划|建议|必要时|择期|待[^；。]{0,8}后')
# "较前日下降" and "由前日14μg/min减至" compare against an earlier value; they do
# not state when the clause itself happened. Removing the baseline keeps the
# section date instead of silently moving the whole clause days backwards.
COMPARISON = re.compile(r'(?:较|比|相较于|相较|相比|较之|对比|由|自|从)\s*(?:前一日|前日|昨日|昨天|前天)')
RELATIVE = re.compile(r'昨日|昨天|前日|前天')
LEADING_RELATIVE = re.compile(r'^\s*(?:于|在|自|至)?\s*(昨日|昨天|前天|前日)')
RELATIVE_OFFSET = {'昨日': 1, '昨天': 1, '前天': 2}


def relative_offset(clean):
    """Offset for a clause that dates itself as "昨日行…"; ambiguous words are refused."""
    if not RELATIVE.search(clean):
        return 0, False
    match = LEADING_RELATIVE.match(clean)
    if match and match[1] in RELATIVE_OFFSET:
        return RELATIVE_OFFSET[match[1]], False
    # "前日" is used for both one and two days back, and a relative word outside
    # the leading position may describe only part of the clause. Never guess.
    return 0, True


def dated_sections(text, start, end, heading, cutoff):
    """Return contiguous literal excerpts and excluded source offsets."""
    spans=[];excluded=[]
    for clause in re.finditer(r'[^；。\n]+[；。\n]?',text[start:end]):
        a,b=start+clause.start(),start+clause.end();body=clause[0]
        if not body.strip():continue
        full=set(FULL.findall(body));short=set(SHORT.findall(body))
        clean=COMPARISON.sub('',body)
        relative=bool(RELATIVE.search(clean))
        mixed=relative and bool(re.search(r'今日|今天|目前',clean))
        if len(full)>1 or len(short)>1 or mixed:
            excluded.append(dict(start=a,end=b,reason='ambiguous_event_date'));continue
        try:
            explicit=date.fromisoformat(next(iter(full))) if full else None
            if short and not explicit:
                candidates=[]
                for year in (heading.year-1,heading.year,heading.year+1):
                    try:candidates.append(date.fromisoformat(f'{year}-{next(iter(short))}'))
                    except ValueError:pass
                explicit=min(candidates,key=lambda d:abs((d-heading).days)) if candidates else None
            if short and explicit is None:raise ValueError()
        except ValueError:
            excluded.append(dict(start=a,end=b,reason='invalid_event_date'));continue
        day=explicit or heading
        if explicit and explicit!=heading and PLAN.search(body):day=heading
        elif day>cutoff:
            excluded.append(dict(start=a,end=b,reason='after_summary_cutoff'));continue
        if not explicit:
            offset,ambiguous=relative_offset(clean)
            if ambiguous:
                excluded.append(dict(start=a,end=b,reason='ambiguous_relative_date'));continue
            day-=timedelta(days=offset)
        if spans and spans[-1]['date']==day and spans[-1]['end']==a:
            spans[-1]['end']=b
        else:spans.append(dict(date=day,start=a,end=b))
    return spans,excluded


def explicitly_dated_exam_sections(text, cutoff):
    """Read explicitly dated exam clauses; no date carries to the next clause.

    An undated result, a proposed test, or a multi-date clause is not silently
    assigned to the summary cutoff or a neighbouring dated result.
    """
    spans=[];excluded=[]
    for clause in re.finditer(r'[^；。\n]+[；。\n]?',text):
        body=clause[0];a,b=clause.span()
        if not body.strip():continue
        if not FULL.search(body) and not SHORT.search(body):
            excluded.append(dict(start=a,end=b,reason='exam_date_unknown'));continue
        if PLAN.search(body):
            excluded.append(dict(start=a,end=b,reason='exam_planned_not_observed'));continue
        parsed,omitted=dated_sections(text,a,b,cutoff,cutoff)
        spans.extend(parsed);excluded.extend(omitted)
    return spans,excluded
