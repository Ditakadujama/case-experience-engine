"""Independently check literal date attribution in 100 active summary snapshots."""
from collections import Counter, defaultdict
from datetime import date
import json
from pathlib import Path
import re
import sys

import pymysql

root=Path('/data/clinical-trajectory-matcher')
sys.path.insert(0,str(root/'src'))
from clinical_matcher.config import Settings
from clinical_matcher.models import ArchiveRow

FIELD='post_transfer_condition'
HEADING=re.compile(r'^\s*(20\d\d-\d\d-\d\d)[：:]',re.MULTILINE)
SHORT_CLOCK=re.compile(r'(?<![\d.])(\d{2}-\d{2})[ T]+\d{1,2}:\d{2}(?!\d)')
FULL=re.compile(r'(?<!\d)20\d\d-\d\d-\d\d(?!\d)')
RELATIVE_OR_SHORT=re.compile(r'昨日|昨天|前日|前天|明日|明天|后天|\d{1,2}[月/-]\d{1,2}[日号 ]')
PLAN=re.compile(r'拟|计划|建议|择期|必要时|待.{0,8}后')
TREND=re.compile(r'^\s*病情发展趋势[：:]',re.MULTILINE)
settings=Settings.load(root)
source=settings.active_sources()[0]
counts=Counter()
failures=Counter()
db=pymysql.connect(host=settings.state_db_host,port=settings.state_db_port,user=settings.state_db_user,
    password=settings.state_db_password,database=settings.state_db_name,connect_timeout=8,read_timeout=30)
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    cursor.execute("""SELECT h.parent_key,v.payload FROM summary_heads h
        JOIN record_versions v ON v.record_key=h.record_key AND v.content_hash=h.content_hash
        WHERE JSON_UNQUOTE(JSON_EXTRACT(v.payload,'$.source'))=%s
        ORDER BY SHA2(CONCAT('date-audit-20261110:',h.parent_key),256) LIMIT 180""",(source,))
    candidates=cursor.fetchall()
    if globals().get('TARGET_CHANGED', False):
        import types
        from clinical_matcher.summary import project_summary
        previous_path=Path('/data/.ce-remediation-20261110/before-date-release-b7e5083ee9fdfa1b/summary.py')
        previous=types.ModuleType('clinical_matcher._previous_date_parser')
        exec(compile(previous_path.read_bytes(),str(previous_path),'exec'),previous.__dict__)
        excluded={'content_hash':True,'metadata':{'parser_version'}}
        candidates=[]
        last=''
        while True:
            cursor.execute("""SELECT h.parent_key,v.payload FROM summary_heads h
                JOIN record_versions v ON v.record_key=h.record_key AND v.content_hash=h.content_hash
                WHERE h.parent_key>%s AND JSON_UNQUOTE(JSON_EXTRACT(v.payload,'$.source'))=%s
                ORDER BY h.parent_key LIMIT 50""",(last,source))
            page=cursor.fetchall()
            if not page:
                break
            for key,raw in page:
                row=ArchiveRow.model_validate_json(raw)
                old=[item.model_dump(exclude=excluded) for item in previous.project_summary(row)]
                new=[item.model_dump(exclude=excluded) for item in project_summary(row)]
                if old!=new:
                    candidates.append((key,raw))
            last=page[-1][0]
    seen=set()
    for group,raw in candidates:
        parent=ArchiveRow.model_validate_json(raw)
        if parent.patient_id in seen:
            continue
        source_text=parent.fields[FIELD]
        trend=TREND.search(source_text)
        headings=list(HEADING.finditer(source_text,0,trend.start() if trend else len(source_text)))
        if not headings:
            continue
        cursor.execute("""SELECT r.payload FROM summary_members m
            JOIN records r ON r.record_key=m.record_key
            WHERE m.parent_key=%s""",(group,))
        rows=[ArchiveRow.model_validate_json(row[0]) for row in cursor.fetchall()]
        if not rows:
            failures['missing_projected_rows']+=1
            continue
        by_offset=defaultdict(list)
        for row in rows:
            if row.metadata.get('parser_version')!='summary-projection-2':
                failures['wrong_projection_version']+=1
            for span in row.metadata.get('segments',[]):
                if span['field']!=FIELD:
                    continue
                start,end=span['source_start'],span['source_end']
                source_quote=source_text[start:end]
                projected_quote=row.fields[FIELD][span['start']:span['end']]
                if (source_quote!=projected_quote or not (0<=start<end<=len(source_text))
                        or row.metadata.get('source_content_hash')!=parent.content_hash):
                    failures['source_quote_or_version_mismatch']+=1
                by_offset[(start,end)].append((row.archive_date,str(span['date']),span['role']))
        checked=0
        for i,heading in enumerate(headings):
            stop=headings[i+1].start() if i+1<len(headings) else trend.start() if trend else len(source_text)
            header_day=date.fromisoformat(heading[1])
            prior_explicit=False
            # Compute literal dates from source clauses before looking at projected records.
            for clause in re.finditer(r'[^；。\n]+[；。\n]?',source_text[heading.end():stop]):
                text=clause[0]
                explicit=FULL.findall(text)
                short=SHORT_CLOCK.findall(FULL.sub('',text))
                remaining=SHORT_CLOCK.sub('',FULL.sub('',text))
                if not text.strip() or PLAN.search(text) or RELATIVE_OR_SHORT.search(remaining):
                    continue
                if len(explicit)+len(short)>1:
                    continue
                if explicit:
                    expected=date.fromisoformat(explicit[0])
                elif short:
                    alternatives=[]
                    for year in (header_day.year-1,header_day.year,header_day.year+1):
                        try:
                            alternatives.append(date.fromisoformat(f'{year}-{short[0]}'))
                        except ValueError:
                            continue
                    if not alternatives:
                        continue
                    expected=min(alternatives,key=lambda day:abs((day-header_day).days))
                else:
                    expected=header_day
                has_explicit=bool(explicit or short)
                if expected>parent.archive_date:
                    continue
                start,end=heading.end()+clause.start(),heading.end()+clause.end()
                actual=by_offset.get((start,end),[])
                category='explicit_iso_clauses' if explicit else ('explicit_short_clock_clauses' if short else 'heading_date_clauses')
                counts[category]+=1
                checked+=1
                if actual!=[(expected,str(expected),'current')]:
                    failures[category]+=1
                if not has_explicit and prior_explicit:
                    counts['heading_clauses_after_cross_date']+=1
                if has_explicit and expected!=header_day:
                    prior_explicit=True
        if checked:
            seen.add(parent.patient_id)
        if len(seen)>=100:
            break
    db.rollback()
print(json.dumps({'patients_checked':len(seen),'counts':dict(counts),
    'failures':dict(failures),'scope':'literal_dates_and_source_offsets_only'},indent=2))
