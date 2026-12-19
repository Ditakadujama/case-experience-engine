"""Deterministic, evidence-preserving projection of cumulative ICU summaries.

A projection is a retrospective event-date view of a source snapshot. It never
claims that the snapshot was available on the date of an event.
"""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import re
from .models import ArchiveRow, digest

SUMMARY_FIELDS = ('transfer_before_or_reason', 'post_transfer_condition', 'transfer_exam_results')
PARSER_VERSION = 'summary-projection-4'
HEAD = re.compile(r'(?m)^[ \t]*(\d{4}-\d{2}-\d{2})[ \t]*[：:]')
TREND = re.compile(r'(?m)^[ \t]*病情发展趋势[：:]')
FULL_DATE = re.compile(r'(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)')
# A short date is only recognized with a clock: lab ranges such as 7.35-7.45
# must never become event dates.
SHORT_DATE = re.compile(r'(?<![\d.])(\d{2}-\d{2})[ T]+\d{1,2}:\d{2}(?!\d)')
REENTRY = re.compile(r'再次(?:转入|入科|入住)|再入(?:ICU|科)|重返ICU', re.I)
REENTRY_DAY = re.compile(r'(?:再次(?:转入|入科|入住)|再入(?:ICU|科)|重返ICU)[^；。\n]{0,12}?(?:第\s*(\d+)\s*天|[dD]\s*(\d+))', re.I)
PLAN = re.compile(r'拟|计划|建议|必要时|择期|待[^；。]{0,8}后')
MISSING = re.compile(r'^\s*原始记录未提供可确认的')
SCOPE = '按事件日期回顾性截取最新摘要；不代表截止日当时可获得的信息，也不预测后续病程。'
# "较前日下降" and "由前日14μg/min减至" compare against an earlier value; they do
# not date the clause. Only a clause-leading 昨日/昨天/前天 moves the event day.
COMPARISON = re.compile(r'(?:较|比|相较于|相较|相比|较之|对比|由|自|从)\s*'
                        r'(?:前一日|前日|昨日|昨天|前天)')
RELATIVE = re.compile(r'昨日|昨天|前日|前天')
LEADING_RELATIVE = re.compile(r'^\s*(?:于|在|自|至)?\s*(昨日|昨天|前天|前日)')
RELATIVE_OFFSET = {'昨日': 1, '昨天': 1, '前天': 2}


def _relative_offset(body):
    """Offset for a clause that dates itself as "昨日行…"; ambiguous words are refused."""
    clean = COMPARISON.sub('', body)
    if not RELATIVE.search(clean):
        return 0, False
    match = LEADING_RELATIVE.match(clean)
    if match and match[1] in RELATIVE_OFFSET:
        return RELATIVE_OFFSET[match[1]], False
    # "前日" is used for both one and two days back, and a relative word outside
    # the leading position may describe only part of the clause. Never guess.
    return 0, True



def source_group(row):
    return digest([row.source, row.patient_id, row.encounter_id])[:24]


def version_time(row):
    value = row.metadata.get('generated_at') or row.metadata.get('updated_at') or ''
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).isoformat()
    except (ValueError, TypeError):
        return ''


def _date_in(text, anchor):
    match = FULL_DATE.search(text)
    if match:
        try:
            return date.fromisoformat(match[1])
        except ValueError:
            return None
    match = SHORT_DATE.search(text)
    if match:
        # Choose the nearest year to the enclosing heading, including New Year.
        values = []
        for year in (anchor.year - 1, anchor.year, anchor.year + 1):
            try: values.append(date.fromisoformat(f'{year}-{match[1]}'))
            except ValueError: pass
        if values: return min(values, key=lambda d: abs((d-anchor).days))
    return None


def project_summary(row: ArchiveRow) -> list[ArchiveRow]:
    """Project only dated evidence; retain all excluded spans in the parent snapshot.

    Segment offsets are checked against the exact source text, not a rewritten
    clinical narrative. Undated initial/context/trend text stays out of matching.
    """
    if row.input_kind != 'summary': return [row]
    text = row.fields['post_transfer_condition']
    trend = TREND.search(text)
    end = trend.start() if trend else len(text)
    heads = list(HEAD.finditer(text, 0, end))
    if not heads: raise ValueError('患者摘要缺少 YYYY-MM-DD： 日期段，未将整篇摘要当作一天导入')
    try:
        days = [date.fromisoformat(h[1]) for h in heads]
    except ValueError as exc:
        raise ValueError('病程日期标题格式不合法') from exc
    if any(d > row.archive_date for d in days): raise ValueError('病程日期段晚于摘要截止日')
    if days != sorted(set(days)): raise ValueError('患者摘要日期段重复或逆序，未自动合并')
    warnings = ['输入为上游生成的摘要，证据只能追溯到该摘要版本。', SCOPE]
    excluded = []
    spans = []
    temporal_ambiguous = False
    def exclude(field, start, stop, reason):
        if row.fields[field][start:stop].strip():
            excluded.append({'field':field,'start':start,'end':stop,'reason':reason})
    def add(field, start, stop, day, role='current'):
        nonlocal temporal_ambiguous
        body=row.fields[field][start:stop]
        ambiguous_time=len(set(FULL_DATE.findall(body)))>1 or len(set(SHORT_DATE.findall(body)))>1 or bool(re.search(r'昨日|昨天|前日|前天',body) and re.search(r'今日|今天|目前',body))
        temporal_ambiguous |= ambiguous_time
        if ambiguous_time:
            exclude(field,start,stop,'同句日期归属不唯一')
            return
        if stop > start and row.fields[field][start:stop].strip():
            spans.append({'field':field,'source_start':start,'source_end':stop,'date':day,'role':role,'time_ambiguous':ambiguous_time})
    exclude('post_transfer_condition', 0, heads[0].start(), '无日期前文')
    if trend: exclude('post_transfer_condition', trend.start(), len(text), '整体趋势不作为独立事实')
    for i, head in enumerate(heads):
        day = days[i]
        stop = heads[i+1].start() if i+1 < len(heads) else end
        # Clauses with an explicit cross-day event get their own event date.
        # Keep plans on the document day and force planned, rather than treating
        # a future date in a plan as an observation.
        for clause in re.finditer(r'[^；。\n]+[；。\n]?', text[head.end():stop]):
            start, finish = head.end()+clause.start(), head.end()+clause.end()
            body = clause[0]
            explicit = _date_in(body, day)
            if explicit and explicit != day and PLAN.search(body):
                add('post_transfer_condition', start, finish, day, 'planned'); continue
            if explicit and explicit > row.archive_date:
                exclude('post_transfer_condition', start, finish, '超出摘要截止日的事件时间'); continue
            # Relative days have an unambiguous enclosing heading. Keep the exact
            # wording; extraction uses the supplied anchor, never invents a clock.
            event_day = explicit or day
            if not explicit:
                offset, ambiguous = _relative_offset(body)
                if ambiguous:
                    exclude('post_transfer_condition', start, finish, '相对日期归属不唯一'); continue
                event_day -= timedelta(days=offset)
            add('post_transfer_condition', start, finish, event_day)
    # Exam fields mix first/last nursing observations and dated investigations.
    # Each exam clause needs its own explicit date. A date in a preceding result
    # or historical operation is not a heading for later undated observations.
    field = 'transfer_exam_results'; exam = row.fields[field]
    for line in re.finditer(r'[^；。\n]+[；。\n]?', exam):
        body = line[0]; stripped = body.strip()
        if not stripped: continue
        section = bool(re.match(r'^(?:转入/转出时问诊、查体及关键检验摘要|转出时最近记录|重要检查结果)[：:]\s*$', stripped))
        if section:
            exclude(field, line.start(), line.end(), '章节标题'); continue
        explicit = _date_in(body, row.archive_date)
        if explicit and explicit > row.archive_date:
            exclude(field, line.start(), line.end(), '超出摘要截止日的检查'); continue
        day = explicit
        if day is None or MISSING.match(body):
            exclude(field, line.start(), line.end(), '未可靠定位检查日期'); continue
        if PLAN.search(body):
            # A dated future investigation plan is not evidence that it occurred.
            exclude(field, line.start(), line.end(), '检查计划不作为已发生检查'); continue
        add(field, line.start(), line.end(), day)
    exclude('transfer_before_or_reason', 0, len(row.fields['transfer_before_or_reason']), '无可靠事件日期的初始背景，仅保留原文')
    if not spans: raise ValueError('摘要没有可用的带日期事件')
    # Re-entry counters are evidence for a boundary only when repeated consistently.
    proposed = Counter(); explicit_boundaries = set(); ambiguous = False
    for span in spans:
        if span['role'] != 'current' or span['field'] != 'post_transfer_condition': continue
        body = row.fields[span['field']][span['source_start']:span['source_end']]
        matches = list(REENTRY_DAY.finditer(body))
        if matches:
            for m in matches:
                n = int(m[1] or m[2])
                if 1 <= n <= 365:
                    proposed[span['date'] - timedelta(days=n-1)] += 1
        elif REENTRY.search(body):
            if re.search(r'(?:今日|本日|当天).{0,10}(?:再次转入|再入科|再次入住|重返ICU)', body):
                explicit_boundaries.add(span['date'])
            else: ambiguous = True
    candidates = sorted(set(proposed) | explicit_boundaries)
    clusters = []
    for d in candidates:
        if clusters and (d-clusters[-1][-1]).days <= 2: clusters[-1].append(d)
        else: clusters.append([d])
    boundaries=[];boundary_ranges=[]
    for cluster in clusters:
        if len(cluster)>1:
            ambiguous=True
            boundary_ranges.append([str(cluster[0]),str(cluster[-1])])
            # One tentative transition, never two admissions on adjacent dates
            # merely because upstream ICU day counters disagree.
            boundaries.append(cluster[0])
        elif proposed[cluster[0]]>=2 or cluster[0] in explicit_boundaries:
            boundaries.append(cluster[0])
        else: ambiguous=True
    first = min(days)
    boundaries = [d for d in boundaries if first < d <= row.archive_date]
    if boundaries: warnings.append('依据重复的再次入科天数或明确当日转入记录切分 ICU 阶段；阶段标识不是住院号。')
    if ambiguous: warnings.append('存在无法可靠定位的再次入科描述，阶段边界待确认，结果不能标记严格相似。')
    if temporal_ambiguous: warnings.append('存在同一语句涉及多个日期的内容，相关语句已隔离，未用于病程匹配。')
    if excluded: warnings.append('未定日期背景、整体趋势及未能定位时间的检查保留在源快照，不参与病程匹配。')
    # Bucket by episode and event day, retaining a map for every joined slice.
    bucket = defaultdict(list)
    for span in spans:
        start = max([first] + [b for b in boundaries if b <= span['date']])
        bucket[(start, span['date'])].append(span)
    result = []
    parent_group = source_group(row)
    for (episode, day), parts in sorted(bucket.items()):
        fields = {}; mappings = []
        for part in parts:
            field = part['field']; original = row.fields[field][part['source_start']:part['source_end']]
            prior = fields.get(field, '')
            start = len(prior) + (1 if prior else 0)
            fields[field] = prior + ('\n' if prior else '') + original
            mappings.append({**part,'date':str(day),'start':start,'end':start+len(original)})
        metadata = {
            'summary_parent_group':parent_group,'source_record_key':row.record_key,'source_content_hash':row.content_hash,
            'summary_through_date':str(row.archive_date),'generated_at':row.metadata.get('generated_at'),
            'parser_version':PARSER_VERSION,'episode_start':str(episode),'episode_ambiguous':ambiguous,'episode_boundary_ranges':boundary_ranges,'temporal_ambiguous':temporal_ambiguous,
            'segments':mappings,'excluded_spans':excluded,'projection_warnings':warnings,
            'time_scope':'retrospective','source_generation_status':row.metadata.get('generation_status','unknown'),
        }
        derived = ArchiveRow(id=f'{parent_group}:{episode}:{day}',patient_id=row.patient_id,archive_date=day,
            encounter_id=f'{row.encounter_id}:icu-stage:{episode}',fields=fields,metadata=metadata,
            source=row.source,input_kind='summary_day')
        derived.content_hash = digest(derived.model_dump(exclude={'content_hash'}))
        result.append(derived)
    return result
