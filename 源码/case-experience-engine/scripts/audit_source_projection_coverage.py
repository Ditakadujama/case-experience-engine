"""Run on the matcher host with direct_server_check.py. Both databases are read only."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

import pymysql

STAGE = Path(globals().get('STAGE','/data/.ce-remediation-20261110/matcher-ad81495836182a08'))
sys.path.insert(0, str(STAGE / 'src'))
from clinical_matcher.config import Settings
from clinical_matcher.ingest import MySQLSource, identifier, normalize_row
from clinical_matcher.summary import PARSER_VERSION, project_summary, source_group, version_time


def audit():
    started = datetime.now(timezone.utc).isoformat()
    settings = Settings.load(Path('/data/clinical-trajectory-matcher'))
    source = MySQLSource(settings)
    if not settings.active_sources():
        raise ValueError('active_source_not_configured')

    upstream = {}
    patients = set()
    counts = Counter()
    with source.connect() as db, db.cursor(pymysql.cursors.SSDictCursor) as cursor:
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        cursor.execute(f"""SELECT *,
            (summary_through_date IS NOT NULL AND
             COALESCE(post_transfer_condition REGEXP %s, 0)) AS _audit_eligible
            FROM {identifier(settings.source_table)}
            ORDER BY patient_id,summary_through_date,id""",
            (r'^[[:space:]]*[0-9]{4}-[0-9]{2}-[0-9]{2}[：:]',))
        for raw in cursor:
            counts['upstream_rows'] += 1
            eligible = raw.pop('_audit_eligible')
            if raw.get('patient_id'):
                patients.add(str(raw['patient_id']))
            if not eligible:
                counts['excluded_by_source_filter'] += 1
                continue
            try:
                row = normalize_row(raw, source.source_name, settings.encounter_column)
                days = project_summary(row)
            except (TypeError, ValueError):
                counts['unprojectable_after_filter'] += 1
                continue
            counts['accepted_source_rows'] += 1
            group = source_group(row)
            rank = (row.archive_date, version_time(row), row.id)
            if group not in upstream or rank >= upstream[group][0]:
                upstream[group] = (rank, row.record_key, row.content_hash,
                    {day.record_key:day.content_hash for day in days})
        db.rollback()

    state = pymysql.connect(host=settings.state_db_host, port=settings.state_db_port,
        user=settings.state_db_user, password=settings.state_db_password,
        database=settings.state_db_name, connect_timeout=8, read_timeout=30)
    heads = {}
    indexed = {}
    with state, state.cursor() as cursor:
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        cursor.execute('SELECT parent_key,record_key,content_hash FROM summary_heads')
        heads.update((group, (record, digest)) for group, record, digest in cursor)
        cursor.execute("""SELECT r.record_key, m.parent_key, r.content_hash, e.record_key IS NOT NULL,
            JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.status'))
            FROM records r LEFT JOIN summary_members m ON m.record_key=r.record_key
            LEFT JOIN extracts e ON e.record_key=r.record_key AND e.content_hash=r.content_hash
                AND e.configuration=%s
            WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source'))=%s""",
            (settings.fingerprint(), settings.active_sources()[0]))
        indexed.update((record, (group, content_hash, extracted, status))
            for record, group, content_hash, extracted, status in cursor)
        state.rollback()

    expected = set()
    for group, (_, record, digest, days) in upstream.items():
        head = heads.get(group)
        if head is None:
            counts['source_groups_without_head'] += 1
        elif head != (record, digest):
            counts['source_groups_with_different_head'] += 1
        else:
            counts['source_groups_with_matching_head'] += 1
        for day, expected_hash in days.items():
            expected.add(day)
            actual = indexed.get(day)
            if actual is None:
                counts['expected_day_keys_missing'] += 1
            elif actual[0] != group:
                counts['expected_day_keys_wrong_group'] += 1
            elif head != (record, digest):
                counts['expected_day_keys_with_different_head'] += 1
            else:
                counts['expected_day_keys_on_matching_head'] += 1
                counts['expected_day_payloads_matching' if actual[1] == expected_hash
                       else 'expected_day_payloads_different'] += 1
                status = actual[3] if actual[2] else 'pending'
                counts['matching_head_days_' + (status or 'unknown')] += 1
    counts.update(upstream_unique_patients=len(patients), projectable_source_groups=len(upstream),
        expected_day_keys=len(expected), indexed_active_day_keys=len(indexed),
        indexed_keys_outside_candidate_projection=len(indexed.keys() - expected))
    return {'status': 'OK', 'candidate_parser': PARSER_VERSION,
        'parser_sha256': hashlib.sha256((STAGE/'src/clinical_matcher/summary.py').read_bytes()).hexdigest(),
        'started_utc': started, 'finished_utc': datetime.now(timezone.utc).isoformat(),
        'counts': dict(counts)}


print(json.dumps(audit(), indent=2))
