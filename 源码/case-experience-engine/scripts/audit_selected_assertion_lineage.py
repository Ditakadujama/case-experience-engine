"""Audit actual provenance edges for the frozen 50 assertions on the server."""
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path

from dotenv import dotenv_values
import pymysql

base = Path('/data/.ce-remediation-20261111')
selection = base / 'assertion-source-audit50-v1'
prep = base / 'assertion50-original-preparation-v2'
review = base / 'assertion50-original-review-v1'
output = Path(globals().get('OUTPUT_ROOT', base / 'assertion50-lineage-v1'))
rechecks = globals().get('RECHECK_ROOT')
reconciled = globals().get('RECONCILED_ROOT')
archive_fields = ('daily_overview', 'orders_execution', 'rounds_record', 'progress_record',
                  'abnormal_labs_summary', 'monitoring_data')
raw_fields = ('chief_complaint', 'instrument_test', 'checkout', 'examine', 'doctor_advice',
              'inspection_visit', 'history_illness', 'surgery_record', 'monitor', 'operation_record')


def read(path):
    return json.loads(path.read_text())


def digest(text):
    return sha256(text.encode()).hexdigest()


rechecks_by_sample = {}
if rechecks:
    for path in Path(rechecks).glob('R*.private.json'):
        item = read(path)
        if item['result']['status'] == 'VALIDATED':
            rechecks_by_sample.setdefault(item['sample'], []).append(item)
final_statuses = {}
if reconciled:
    final_statuses = {row['sample']: row['status'] for row in read(Path(reconciled) / 'reconciled.private.json')}


manifest = read(selection / 'summary.json')
assert sha256((selection / 'selected.private.json').read_bytes()).hexdigest() == manifest['selection_sha256']
selected = read(selection / 'selected.private.json')
assert len(selected) == 50 and read(review / 'summary.json')['status'] == 'FINISHED'
config = dotenv_values('/data/case-experience-engine/.env')
counts = Counter()
rows = []
cache = {}
db = pymysql.connect(host=config['CE_SOURCE_DB_HOST'], port=int(config.get('CE_SOURCE_DB_PORT') or 3306),
                     user=config['CE_SOURCE_DB_USER'], password=config['CE_SOURCE_DB_PASSWORD'],
                     database='chat_history02', cursorclass=pymysql.cursors.DictCursor,
                     connect_timeout=8, read_timeout=40)


def current_records(cursor, patient, day):
    key = (patient, day)
    if key not in cache:
        cursor.execute('SELECT id,origin,content_sha256,source_info_ids,' + ','.join(archive_fields)
                       + ' FROM icu_daily_archive WHERE patient_id=%s AND archive_date=%s', key)
        archives = cursor.fetchall()
        cursor.execute('SELECT info_id,' + ','.join(raw_fields)
                       + ' FROM patient_info WHERE patient_id=%s AND date=%s', key)
        originals = {str(row['info_id']): row for row in cursor.fetchall()}
        cache[key] = (archives, originals)
    return cache[key]


with db, db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    for index, member in enumerate(selected, 1):
        unit, timeline = member['unit'], member['timeline']
        name = f'U{index:03d}.private.json'
        prepared_path = prep / name
        prepared, reviewed = read(prepared_path), read(review / name)
        assert prepared['selection_signature'] == member['assertion_signature']
        assert prepared['claim_sha256'] == digest(unit['text'])
        assert reviewed['parent_sha256'] == sha256(prepared_path.read_bytes()).hexdigest()
        snapshot = timeline['raw_source_snapshot']
        version = digest(json.dumps(snapshot, sort_keys=True, ensure_ascii=False))
        events = {event['event_id']: event for event in timeline['events']}
        summary_ok = set(unit['event_refs']) == {event['event_id'] for event in unit['events']}
        for event in unit['events']:
            bound = events.get(event['event_id'])
            summary_ok &= bool(bound and all(event[key] == bound[key] for key in ('occurred_at', 'source_refs')))
            for ref in event['source_refs']:
                text = snapshot.get(ref['field']) or ''
                start, end = ref.get('source_start'), ref.get('source_end')
                summary_ok &= bool(isinstance(start, int) and isinstance(end, int)
                                   and 0 <= start < end <= len(text) and text[start:end] == ref['quote']
                                   and ref['version'] == version and ref['record_id'] == str(snapshot['id']))
        counts['summary_event_binding_verified'] += summary_ok
        documents = {}
        for doc in prepared['request']['original_documents']:
            binding = prepared['bindings'][doc['id']]
            key = (str(binding['record_id']), binding['field'], binding['field_sha256'])
            documents[key] = doc
        accepted = set()
        calls = reviewed['responses'] + reviewed.get('combined_reviews', [])
        for retry in rechecks_by_sample.get(name, []):
            assert retry['parent_sha256'] == sha256((review / name).read_bytes()).hexdigest()
            allowed = {span['id'] for span in retry['request']['original_spans']}
            assert all(set(clause['span_ids']) <= allowed for clause in retry['proposed']['clauses'])
            calls.append({'output': retry['proposed']})
        for call in calls:
            if not call.get('error_type'):
                accepted.update(ref for clause in call['output']['clauses'] for ref in clause['span_ids'])
        evidence = []
        for identifier in sorted(accepted):
            binding = reviewed['source_span_bindings'][identifier]
            key = (str(binding['record_id']), binding['field'], binding['field_sha256'])
            doc = documents[key]
            date = datetime.fromisoformat(doc['date']).date()
            archives, originals = current_records(cursor, timeline['patient_id'], date)
            text = originals.get(key[0], {}).get(key[1]) or ''
            version_matches = digest(text) == key[2] == digest(doc['text'])
            start, end = binding['source_start'], binding['source_end']
            assert 0 <= start < end <= len(doc['text'])
            quote = doc['text'][start:end]
            links = []
            for archive in archives:
                pointers = {str(value) for value in json.loads(archive['source_info_ids'] or '[]')}
                if key[0] not in pointers:
                    continue
                matches = []
                if version_matches and len(quote.strip()) >= 16:
                    for field in archive_fields:
                        archive_text = archive[field] or ''
                        position = archive_text.find(quote)
                        if position >= 0:
                            matches.append({'field': field, 'field_sha256': digest(archive_text),
                                            'start': position, 'end': position + len(quote)})
                links.append({'archive_id': archive['id'], 'archive_version': archive['content_sha256'],
                              'origin': archive['origin'], 'literal_span_matches': matches})
            counts['accepted_original_spans'] += 1
            counts['original_span_field_version_matches_current'] += version_matches
            counts['original_spans_with_same_day_archive_pointer'] += bool(links)
            counts['original_spans_literal_in_linked_archive'] += any(link['literal_span_matches'] for link in links)
            evidence.append({'span_id': identifier, 'source_table': 'chat_history02.patient_info',
                             'source_date': str(date), 'original_binding': binding,
                             'current_field_version_matches': version_matches, 'same_day_archive_links': links})
        counts['assertions_with_original_citations'] += bool(evidence)
        counts['assertions_with_literal_archive_span'] += any(
            link['literal_span_matches'] for span in evidence for link in span['same_day_archive_links'])
        counts['assertions_with_all_original_spans_linked'] += bool(evidence) and all(
            span['current_field_version_matches'] and span['same_day_archive_links'] for span in evidence)
        rows.append({'sample': member['sample'], 'assertion_signature': member['assertion_signature'],
                     'summary_event_binding_verified': summary_ok, 'summary_snapshot_sha256': version,
                     'review_status': final_statuses.get(name, reviewed['result']['status']), 'original_evidence': evidence,
                     'actual_summary_generation_input_lineage': 'UNVERIFIED',
                     'original_first_available_at': None, 'full_lineage_status': 'UNVERIFIED'})
    db.rollback()

os.umask(0o077)
output.mkdir(mode=0o700, exist_ok=False)
private = output / 'lineage.private.json'
private.write_text(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
report = {'status': 'FINISHED', 'assertions': len(rows), 'counts': dict(counts),
          'review_statuses': dict(Counter(row['review_status'] for row in rows)),
          'full_generation_lineage_verified': 0, 'first_availability_verified': 0,
          'selection_sha256': manifest['selection_sha256'],
          'lineage_sha256': sha256(private.read_bytes()).hexdigest(),
          'scope': 'same-patient/day pointers and observed source versions; actual generation input and clinical adjudication remain unverified'}
(output / 'summary.json').write_text(json.dumps(report, indent=2))
print(json.dumps(report))
