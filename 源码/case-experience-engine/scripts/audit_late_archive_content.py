"""Locate text shared with later-dated parents without exporting clinical content."""
from collections import Counter
import json
import re
from dotenv import dotenv_values
import pymysql

settings = dotenv_values('/data/case-experience-engine/.env')
connection = pymysql.connect(
    host=settings['CE_SOURCE_DB_HOST'], port=int(settings.get('CE_SOURCE_DB_PORT') or 3306),
    user=settings['CE_SOURCE_DB_USER'], password=settings['CE_SOURCE_DB_PASSWORD'],
    database='chat_history02', connect_timeout=8, read_timeout=35,
)
source_fields = ('chief_complaint', 'instrument_test', 'checkout', 'examine',
                 'doctor_advice', 'inspection_visit', 'history_illness',
                 'surgery_record', 'monitor', 'operation_record')
archive_fields = ('daily_overview', 'orders_execution', 'rounds_record',
                  'progress_record', 'abnormal_labs_summary', 'monitoring_data')

def normalize(text):
    return re.sub(r'\s+', '', text or '')

def excerpts(fields):
    return {part for text in fields for raw in re.split(r'[。；;\r\n]+', text or '')
            if len(part := normalize(raw).strip('，,：:')) >= 16}

def parse_ids(raw_ids):
    return {int(i) for i in json.loads(raw_ids or '[]')
            if isinstance(i, (str, int)) and str(i).isascii() and str(i).isdecimal()}

counts = Counter()
with connection, connection.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    cursor.execute('SELECT patient_id,archive_date,source_info_ids,'+','.join(archive_fields)+
                   " FROM icu_daily_archive ORDER BY SHA2(CONCAT('daily-parent-audit:',id),256) LIMIT 200")
    rows = cursor.fetchall()
    counts['sampled_archives'] = len(rows)
    all_ids = sorted({i for _, _, pointers, *_ in rows for i in parse_ids(pointers)})
    parent_dates = {}
    for offset in range(0, len(all_ids), 500):
        batch = all_ids[offset:offset+500]
        cursor.execute('SELECT info_id,patient_id,date FROM patient_info WHERE info_id IN ('+
                       ','.join(['%s']*len(batch))+')', batch)
        parent_dates.update({i: (patient, date) for i, patient, date in cursor.fetchall()})
    for patient, archive_date, raw_ids, *archive in rows:
        ids = {i for i in parse_ids(raw_ids) if i in parent_dates and parent_dates[i][0] == patient
               and parent_dates[i][1] is not None and parent_dates[i][1] > archive_date}
        if not ids:
            continue
        cursor.execute('SELECT info_id,date,'+','.join(source_fields)+
                       ' FROM patient_info WHERE patient_id=%s', (patient,))
        earlier, later = [], []
        for identifier, row_date, *fields in cursor.fetchall():
            if row_date is None or row_date <= archive_date:
                earlier.extend(normalize(text) for text in fields)
            elif identifier in ids:
                later.append((row_date, fields))
        if not later:
            continue
        counts['archives_with_later_dated_parents'] += 1
        counts['later_dated_pointers'] += len(later)
        archive_text = [normalize(text) for text in archive]
        shared = set()
        explicit_later_dates = set()
        mentions = set()
        for row_date, fields in later:
            dates = (row_date.isoformat(), row_date.strftime('%Y/%m/%d'),
                     f'{row_date.year}年{row_date.month}月{row_date.day}日')
            if any(date in text for date in dates for text in archive_text):
                mentions.add(row_date)
            for excerpt in excerpts(fields):
                if not any(excerpt in text for text in archive_text):
                    continue
                if any(excerpt in text for text in earlier):
                    continue
                shared.add(excerpt)
                if any(date in excerpt for date in dates):
                    explicit_later_dates.add(excerpt)
        counts['archives_with_later_parent_text_overlap'] += bool(shared)
        counts['distinct_later_parent_excerpts_per_archive'] += len(shared)
        counts['archives_with_explicit_later_date_in_shared_excerpt'] += bool(explicit_later_dates)
        counts['archives_mentioning_linked_later_date'] += bool(mentions)
    connection.rollback()
print(json.dumps({'counts':dict(counts),
    'scope':'normalized exact excerpt overlap with linked later-dated rows, excluding matches in earlier or undated rows of the same patient',
    'minimum_excerpt_characters':16,'database_writes':False},indent=2))
