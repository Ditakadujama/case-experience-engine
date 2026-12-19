"""Prepare private original-record experiment materials without model calls.

The source exports are never edited. Candidate splits are not a frozen evaluation
protocol. Clinical narratives retain the measurements used by their authors.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

ZONE = timezone(timedelta(hours=8))
VERSION = 'patient20-preparation-v2'
CATEGORIES = '知情同意书|手术相关记录|病程记录|会诊记录|入院记录|出院记录|讨论相关'
STANDARD = re.compile(
    r'(?m)^(?P<category>[^\n:：。]{1,35})-'
    r'(?P<stamp>\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2})'
    r'(?P<title>[^:\n。]{0,100})[:：]'
)
DATE = re.compile(r'(?<!\d)(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?(?!\d)')
SHORT_CLOCK = re.compile(r'(?<![\d./-])(\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{2})(?!\d)')
PLAN = re.compile(r'拟(?:于|行|予|定|明日)|计划|预计|预约|明日.*(?:行|复查)|建议.*(?:行|复查)')
OMIT_FIELDS = {'monitor': 'bulk_monitoring_series', 'checkout': 'bulk_lab_panels',
               'instrument_test': 'bulk_instrument_data'}
SUPPORT_FIELDS = ('inspection_visit', 'doctor_advice', 'examine', 'surgery_record',
                  'chief_complaint', 'history_illness')
COMMUNICATION = re.compile(r'医患沟通|病危病重通知|拒绝或放弃|自动出院或转院')
ADMIN = re.compile(r'质量评定|质量和安全督查|医保项目|营养风险筛查表|麻醉记录单')
EMPTY = {'', 'null', 'none', '-', 'NULL', 'None'}


def sha(value: str | bytes) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    path.chmod(0o600)


def day_end(value: str) -> datetime:
    return datetime.combine(datetime.strptime(value, '%Y-%m-%d').date(), time.max, ZONE)


def normalize(value: str) -> str:
    return re.sub(r'\s+', ' ', value).strip().rstrip('。')


def redactor(rows):
    identities = {str(row['patient_id']) for row in rows}
    names = set()
    for row in rows:
        names.update(re.findall(r'姓名\s*[:：]\s*([^，,\s;；]{1,12})', row.get('patient_info') or ''))
    def redact(text):
        for value in sorted(identities | names, key=len, reverse=True):
            if value:
                text = text.replace(value, '[身份已隐去]')
        text = re.sub(r'(?:住院号|病案号|身份证号|联系电话|家庭住址)\s*[:：]\s*[^，,;；\n]{1,100}',
                      '[身份字段已隐去]', text)
        text = re.sub(r'(?<!\d)\d{17}[\dXx](?!\d)', '[证件号已隐去]', text)
        text = re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)', '[电话已隐去]', text)
        return text
    return redact


def metadata_fragment(text: str, title: str) -> bool:
    value = normalize(text)
    if value.lower() in EMPTY or value == title or value.replace(' ', '') in {'医患沟通记录', '住院病历质量评定标准'}:
        return True
    # These are fields already represented by the document heading. Numeric
    # scalars are kept: split exports can put transfusion amounts on their own.
    return bool(re.fullmatch(r'\d{4}[-/]\d{2}[-/]\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?', value))


def future_dates(text: str, available: datetime):
    found = []
    for match in DATE.finditer(text):
        try:
            day = datetime(*map(int, match.groups()), tzinfo=ZONE).date()
        except ValueError:
            continue
        if day > available.date():
            found.append(day.isoformat())
    for match in SHORT_CLOCK.finditer(text):
        try:
            day = datetime(available.year, int(match[1]), int(match[2]), tzinfo=ZONE).date()
        except ValueError:
            continue
        if day > available.date():
            found.append(day.isoformat())
    return sorted(set(found))


def future_date_basis(text: str, available: datetime) -> str:
    for match in DATE.finditer(text):
        try:
            if datetime(*map(int,match.groups()),tzinfo=ZONE).date() > available.date():
                return 'explicit_full_date_after_availability_proxy'
        except ValueError:
            pass
    # A month/day in January may describe the preceding November. This is a
    # review candidate, not proof that an event happened in the current year.
    return 'short_date_year_unresolved; current_year_used_only_for_screening'


def parse_headers(text: str, titles: set[str]):
    matches = [(m.start(), m.end(), m['category'], m['stamp'], m['title'].strip(), 'standard')
               for m in STANDARD.finditer(text)]
    known = '|'.join(re.escape(t) for t in sorted(titles, key=lambda t: (-len(t), t)) if t)
    if known:
        # One export loses both the hyphen and the colon in its final seven rows.
        # Restore boundaries using a recognized category, full timestamp and an
        # exact title observed in the regular exports; never invent timestamps.
        fallback = re.compile(rf'(?m)^(?P<category>{CATEGORIES})'
                              rf'(?P<stamp>\d{{4}}/\d{{2}}/\d{{2}} \d{{2}}:\d{{2}}:\d{{2}})'
                              rf'(?P<title>{known})[:：]?')
        matches.extend((m.start(), m.end(), m['category'], m['stamp'], m['title'], 'missing_separators')
                       for m in fallback.finditer(text))
    matches.sort()
    parts = []
    for i, (start, body_start, category, stamp, title, style) in enumerate(matches):
        stop = matches[i + 1][0] if i + 1 < len(matches) else len(text)
        parts.append({'category': category, 'stamp': stamp, 'title': title, 'style': style,
                      'start': start, 'body_start': body_start, 'stop': stop,
                      'body': text[body_start:stop].strip()})
    unparsed = text[:matches[0][0]].strip() if matches else text.strip()
    return parts, unparsed


def clinical_category(category: str, title: str) -> bool:
    if ADMIN.search(title):
        return False
    if category == '知情同意书':
        return bool(COMMUNICATION.search(title))
    return category in {'病程记录', '会诊记录', '入院记录', '出院记录', '手术相关记录', '讨论相关'}


def is_retrospective_summary(doc) -> bool:
    return doc['category'] == '出院记录' or bool(re.search(r'出院前|转出记录|阶段小结|超过30天', doc['title']))


def prepare_patient(rows, study_id, titles, source_hash):
    redact = redactor(rows)
    documents = []
    support = []
    quarantined = []
    stats = Counter()
    by_key = {}
    for row_index, row in enumerate(sorted(rows, key=lambda r: (r['visit_date'], str(r['id'])))):
        visit = row['visit_date']
        source = {'record_id': str(row['id']), 'visit_date': visit, 'field': 'operation_record',
                  'source_sha256': source_hash}
        for field, reason in OMIT_FIELDS.items():
            value = row.get(field) or ''
            stats[reason + '_chars'] += len(value)
        parts, unparsed = parse_headers(row.get('operation_record') or '', titles)
        if unparsed:
            stats['unparsed_operation_rows'] += 1
            quarantined.append({'reason': 'unrecognized_document_boundary', 'source': source,
                                'text': redact(unparsed)})
        grouped = defaultdict(list)
        for part in parts:
            stats['header_fragments'] += 1
            if part['style'] != 'standard':
                stats['recovered_header_fragments'] += 1
            grouped[(part['category'], part['stamp'], part['title'])].append(part)
        for (category, stamp, title), fragments in grouped.items():
            doc_time = datetime.strptime(stamp, '%Y/%m/%d %H:%M:%S').replace(tzinfo=ZONE)
            available = max(doc_time, day_end(visit))
            if doc_time.date().isoformat() != visit:
                stats['documents_with_row_date_mismatch'] += 1
            if not clinical_category(category, title):
                stats['administrative_documents_omitted'] += 1
                continue
            kept = []
            refs = []
            seen = set()
            uncertain = False
            for part in fragments:
                body = part['body']
                ref = {**source, 'char_start': part['body_start'], 'char_end': part['stop'],
                       'fragment_sha256': sha((row.get('operation_record') or '')[part['body_start']:part['stop']])}
                dates = future_dates(body, available)
                # Review future mentions before deleting date-only template fields.
                # Conservatively isolate the whole source fragment, avoiding a
                # false assumption that a plan word covers every future result.
                if dates:
                    uncertain = True
                    quarantined.append({'reason': 'future_date_inside_document', 'document_time': doc_time.isoformat(),
                                        'availability_proxy': available.isoformat(), 'title': title,
                                        'date_check_basis':future_date_basis(body,available),
                                        'future_dates': dates, 'contains_plan_word': bool(PLAN.search(body)),
                                        'source': ref, 'text': redact(body)})
                    stats['future_date_fragments_quarantined'] += 1
                    continue
                if metadata_fragment(body, title):
                    stats['empty_or_template_fragments_omitted'] += 1
                    continue
                signature = sha(normalize(body))
                if signature in seen:
                    stats['duplicate_fragments_omitted'] += 1
                    continue
                seen.add(signature)
                kept.append(redact(body.strip().rstrip('。')))
                refs.append(ref)
            if not kept:
                continue
            text = '\n'.join(kept)
            key = (category, stamp, title, sha(text))
            if key in by_key:
                existing = by_key[key]
                existing['occurrences'].append({'visit_date': visit, 'record_id': str(row['id'])})
                existing['availability_proxy'] = min(existing['availability_proxy'], available.isoformat())
                existing['has_quarantined_fragments'] |= uncertain
                stats['duplicate_document_versions_omitted'] += 1
                continue
            doc = {'document_id': f'{study_id}_DOC_{len(documents)+1:04d}', 'category': category,
                   'title': title, 'document_time': doc_time.isoformat(),
                   'availability_proxy': available.isoformat(),
                   'time_basis': 'max_document_header_and_export_row_day_end',
                   'text': text, 'content_sha256': sha(text), 'source_refs': refs,
                   'occurrences': [{'visit_date': visit, 'record_id': str(row['id'])}],
                   'has_quarantined_fragments': uncertain}
            doc['model_input_allowed'] = not is_retrospective_summary(doc)
            documents.append(doc)
            by_key[key] = doc
        item = {'visit_date': visit, 'record_id': str(row['id']), 'fields': {}}
        for field in SUPPORT_FIELDS:
            value = row.get(field) or ''
            value = re.sub(r'^###[^:：\n]+[:：]\s*', '', value).strip()
            if not value:
                continue
            if field == 'doctor_advice':
                # Itemized order lists do not show execution or result times.
                value = ';'.join(dict.fromkeys(x.strip() for x in value.split(';') if x.strip()))
            item['fields'][field] = {'text': redact(value), 'model_input_allowed': False,
                                     'reason': 'source_preserved_for_review; individual_availability_or_execution_unverified'}
        if item['fields']:
            support.append(item)
    documents.sort(key=lambda d: (d['availability_proxy'], d['document_time'], d['document_id']))
    family = defaultdict(set)
    for doc in documents:
        family[(doc['category'], doc['document_time'], doc['title'])].add(doc['content_sha256'])
    stats['document_keys_with_multiple_versions'] = sum(len(v) > 1 for v in family.values())
    stats['cleaned_document_versions'] = len(documents)
    stats['cleaned_narrative_chars'] = sum(len(d['text']) for d in documents)
    stats['source_rows'] = len(rows)
    stats['source_content_chars'] = sum(len(v) for r in rows for k,v in r.items()
                                        if isinstance(v,str) and k not in {'patient_id','visit_date','created_at'})
    demographics = {}
    first = sorted(rows, key=lambda r:r['visit_date'])[0]
    info = first.get('patient_info') or ''
    for name, pattern in [('sex', r'性别[:：]\s*([^，,\s]+)'), ('age', r'年龄[:：]\s*(\d+岁)')]:
        m = re.search(pattern, info)
        if m:
            demographics[name] = m[1]
    return {'study_id': study_id, 'demographics': demographics,
            'documents': documents, 'supporting_records': support,
            'quarantined_fragments': quarantined, 'stats': dict(stats)}


def candidate_split(patient, visible_days=3, horizon_days=3):
    eligible = [d for d in patient['documents'] if d['model_input_allowed']]
    if not eligible:
        return None
    first_day = datetime.fromisoformat(eligible[0]['availability_proxy']).date()
    anchor = datetime.combine(first_day + timedelta(days=visible_days-1), time.max, ZONE)
    end = anchor + timedelta(days=horizon_days)
    visible, window, later = [], [], []
    for doc in patient['documents']:
        available = datetime.fromisoformat(doc['availability_proxy'])
        if available <= anchor and doc['model_input_allowed']:
            # Do not serialize later occurrences, follow-up statistics or hidden
            # dates into the answer-model payload.
            item = {k:doc[k] for k in ('document_id','category','title','document_time','availability_proxy','text')}
            item['source_refs'] = [r for r in doc['source_refs'] if day_end(r['visit_date']) <= anchor]
            visible.append(item)
        elif anchor < available <= end:
            window.append(doc)
        else:
            later.append(doc)
    input_data = {'study_id':patient['study_id'], 'status':'CANDIDATE_NOT_FROZEN',
                  'anchor_time':anchor.isoformat(), 'demographics':patient['demographics'],
                  'prediction_window_days':horizon_days, 'documents':visible,
                  'source_limitations':['文书时间与日导出日期作为信息可用时间的保守代理，尚无原系统历史版本证明。',
                                        '监测及检验面板已删除；正文中的指标与趋势保留。',
                                        '无明确时间的医嘱及独立查房副本未自动拼入模型输入。']}
    hidden = {'study_id':patient['study_id'], 'role':'EVALUATOR_ONLY_DO_NOT_SEND_TO_ANSWER_MODEL',
              'anchor_time':anchor.isoformat(), 'window_end':end.isoformat(),
              'window_documents':window, 'other_documents':later,
              'labels_status':'NOT_CREATED', 'supporting_records':patient['supporting_records'],
              'quarantined_fragments':patient['quarantined_fragments']}
    for doc in visible:
        assert datetime.fromisoformat(doc['availability_proxy']) <= anchor
        assert datetime.fromisoformat(doc['document_time']) <= anchor
        assert not future_dates(doc['text'], anchor)
    assert not ({d['document_id'] for d in visible} & {d['document_id'] for d in window + later})
    return input_data, hidden


def write_readable_course(path: Path, study: str, documents, candidate=False) -> None:
    heading = '候选当前输入（截断方案尚未冻结）' if candidate else '完整整理病程（包含后续，供人工核对）'
    lines = [f'# {study} {heading}', '',
             '日期未推测修正；保留病程正文中的指标与趋势。时间可用性为代理，仍需源记录核对。', '']
    for doc in documents:
        lines.extend([f'## {doc["document_time"]} {doc["title"]}', '',
                      f'文书编号：{doc["document_id"]}；信息可用时间代理：{doc["availability_proxy"]}', '',
                      doc['text'], ''])
    path.write_text('\n'.join(lines),encoding='utf-8')
    path.chmod(0o600)


def assign_study_ids(patient_ids, existing):
    """Keep retained patients stable and reuse the replaced patient's slot."""
    current = set(patient_ids)
    retained = {item['query_patient_id']:item['study_id'] for item in existing
                if item['query_patient_id'] in current}
    if len(set(retained.values())) != len(retained):
        raise ValueError('Existing patient map has duplicate study IDs')
    vacated = sorted({item['study_id'] for item in existing
                      if item['query_patient_id'] not in current})
    used = set(retained.values())
    next_index = 1
    for pid in patient_ids:
        if pid in retained:
            continue
        if vacated:
            study = vacated.pop(0)
        else:
            while f'P{next_index:02d}' in used:
                next_index += 1
            study = f'P{next_index:02d}'
        retained[pid] = study
        used.add(study)
    return retained


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--input-dir', type=Path, required=True)
    ap.add_argument('--output-dir', type=Path, required=True)
    args = ap.parse_args()
    source_dir = args.input_dir.resolve()
    output = args.output_dir.resolve()
    if output == source_dir or source_dir in output.parents or output in source_dir.parents:
        raise ValueError('Source and output directories must be separate')
    os.umask(0o077)
    files = sorted(source_dir.glob('*.json'))
    if not files:
        raise ValueError('No JSON source files')
    loaded = []
    titles = set()
    all_ids = set()
    record_keys = set()
    for path in files:
        raw = path.read_bytes()
        rows = json.loads(raw)['medical_records']
        ids = {str(r['patient_id']) for r in rows}
        if len(ids) != 1 or not rows:
            raise ValueError(f'Expected one patient per source file: {path.name}')
        pid = next(iter(ids))
        if pid in all_ids:
            raise ValueError('Duplicate patient across source files')
        all_ids.add(pid)
        for row in rows:
            day_end(row['visit_date'])
            key = (pid,str(row['id']))
            if key in record_keys:
                raise ValueError('Duplicate source row key')
            record_keys.add(key)
            titles.update(m['title'].strip() for m in STANDARD.finditer(row.get('operation_record') or ''))
        loaded.append((path,rows,sha(raw),pid))
    map_path = output/'source_map.private.json'
    existing = json.loads(map_path.read_text()) if map_path.exists() else []
    assignments = assign_study_ids([item[3] for item in loaded],existing)
    totals = Counter()
    manifest = []
    private_map = []
    for path,rows,digest,pid in loaded:
        study = assignments[pid]
        patient = prepare_patient(rows,study,titles,digest)
        totals.update(patient['stats'])
        write_json(output/'clinical_course'/f'{study}.json',
                   {k:v for k,v in patient.items() if k not in {'supporting_records','quarantined_fragments'}})
        write_readable_course(output/'clinical_course'/f'{study}.md',study,patient['documents'])
        write_json(output/'supporting_records'/f'{study}.json',patient['supporting_records'])
        write_json(output/'quarantine'/f'{study}.json',patient['quarantined_fragments'])
        entries = patient['documents']
        start = min(d['availability_proxy'] for d in entries)
        finish = max(d['availability_proxy'] for d in entries)
        split = candidate_split(patient)
        split_info = {}
        if split:
            model,hidden = split
            write_json(output/'candidate_split'/'model_inputs'/f'{study}.json',model)
            write_readable_course(output/'candidate_split'/'model_inputs'/f'{study}.md',study,model['documents'],candidate=True)
            write_json(output/'candidate_split'/'evaluator_only'/f'{study}.json',hidden)
            split_info = {'candidate_input_documents':len(model['documents']),
                          'candidate_window_documents':len(hidden['window_documents']),
                          'candidate_input_chars':sum(len(d['text']) for d in model['documents']),
                          'candidate_anchor_time':model['anchor_time']}
        manifest.append({'study_id':study, 'source_sha256':digest, **patient['stats'], **split_info,
                         'record_span_days':(datetime.fromisoformat(finish).date()-datetime.fromisoformat(start).date()).days+1,
                         'status':'PREPARED_REQUIRES_TEMPORAL_REVIEW' if patient['quarantined_fragments'] else 'PREPARED',
                         'candidate_split_status':'NOT_FROZEN',
                         'has_discharge_document':any(d['category']=='出院记录' for d in entries)})
        private_map.append({'study_id':study,'query_patient_id':pid,'source_file':str(path),
                            'source_sha256':digest,'source_row_ids':[str(r['id']) for r in rows]})
        assert sha(path.read_bytes()) == digest, 'Source changed while preparing'
    rules = {'preparation_version':VERSION, 'input_files':len(files), 'unique_patients':len(all_ids),
             'totals':dict(totals), 'model_calls':0, 'source_files_unchanged':True,
             'protocol_status':'DATA_PREPARED; FORECAST_TARGETS_AND_SCORING_NOT_FROZEN',
             'omitted_bulk_fields':OMIT_FIELDS,
             'candidate_split_rule':'first available clinical record day + 2 calendar days, day end; next 3 calendar days',
             'candidate_split_is_formal_test':False,
             'limitations':['Available times are conservative proxies, not verified historical snapshots.',
                            'Future-date detection covers explicit full dates and short dates with clocks, not all semantic leakage.',
                            'Documents with different text at the same header remain separate versions; no backward merging.',
                            'Source mapping and all clinical outputs are private; pseudonyms do not imply full anonymization.']}
    manifest.sort(key=lambda item:item['study_id'])
    private_map.sort(key=lambda item:item['study_id'])
    write_json(output/'manifest.json',{'rules':rules,'patients':manifest})
    write_json(map_path,private_map)
    write_json(output/'preparation_summary.json',rules)
    print(json.dumps({'output':str(output),**rules},ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
