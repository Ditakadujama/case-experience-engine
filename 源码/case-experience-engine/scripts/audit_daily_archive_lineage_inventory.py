"""Reconcile every ICU day archive's declared source rows with the upstream table."""
from collections import Counter, defaultdict
import json
import re
from dotenv import dotenv_values
import pymysql

settings = dotenv_values('/data/case-experience-engine/.env')
db = pymysql.connect(host=settings['CE_SOURCE_DB_HOST'],
    port=int(settings.get('CE_SOURCE_DB_PORT') or 3306), user=settings['CE_SOURCE_DB_USER'],
    password=settings['CE_SOURCE_DB_PASSWORD'], database='chat_history02',
    connect_timeout=8, read_timeout=45)
counts = Counter()
origins = defaultdict(Counter)
patients_with_later_pointers = set()
raw_ids_by_patient = defaultdict(set)
job_id_sets = defaultdict(list)

with db, db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    cursor.execute('SELECT info_id,patient_id,date FROM patient_info')
    parents = {int(key): (patient, day) for key, patient, day in cursor.fetchall()}
    for key, (patient, _) in parents.items():
        raw_ids_by_patient[patient].add(key)
    cursor.execute('SELECT patient_id,archive_date,source_info_ids,source_row_count,origin FROM icu_daily_archive')
    for patient, day, raw, declared, origin in cursor:
        group = origin if isinstance(origin, str) and re.fullmatch(r'[a-zA-Z][a-zA-Z_0-9-]{0,39}', origin) else 'OTHER'
        stats = origins[group]
        stats['archives'] += 1
        values = json.loads(raw) if raw is not None else []
        if not isinstance(values, list):
            stats['invalid_pointer_list'] += 1
            continue
        if len(values) != declared:
            stats['declared_count_mismatch'] += 1
        if not values:
            stats['archives_without_pointers'] += 1
        later = False
        valid_ids = set()
        for item in values:
            stats['pointers'] += 1
            text = str(item)
            if not text.isascii() or not text.isdecimal() or len(text)>20:
                stats['malformed_pointers'] += 1
                continue
            resolved = parents.get(int(text))
            if not resolved:
                stats['unresolved_pointers'] += 1
                continue
            source_patient, source_date = resolved
            if source_patient == patient:
                valid_ids.add(int(text))
            if source_patient != patient:
                stats['cross_patient_pointers'] += 1
            elif source_date is None or day is None:
                stats['unknown_date_pointers'] += 1
            elif source_date < day:
                stats['earlier_pointers'] += 1
            elif source_date > day:
                stats['later_pointers'] += 1
                later = True
            else:
                stats['same_date_pointers'] += 1
        if later:
            stats['archives_with_later_pointers'] += 1
            patients_with_later_pointers.add(patient)
        if group == 'daily_job':
            job_id_sets[patient].append(frozenset(valid_ids))
            if valid_ids and valid_ids == raw_ids_by_patient[patient] and len(valid_ids) == len(values):
                stats['archives_pointing_to_all_current_patient_rows'] += 1
    db.rollback()
for stats in origins.values():
    counts.update(stats)
print(json.dumps({'counts':dict(counts),'by_origin':{k:dict(v) for k,v in origins.items()},
    'patients_with_later_pointers':len(patients_with_later_pointers),
    'daily_job_patients_with_multiple_archives':sum(len(values)>1 for values in job_id_sets.values()),
    'daily_job_patients_with_identical_pointers_across_multiple_archives':sum(
        len(values)>1 and len(set(values))==1 for values in job_id_sets.values()),
    'upstream_rows':len(parents),'database_writes':False,
    'scope':'declared pointers and row dates, not archive text or historical availability'},indent=2))
