"""Check cited summary text against the linked same-day original source fields."""
from collections import Counter
from datetime import datetime
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re

from dotenv import dotenv_values
import pymysql


FIELDS = ('chief_complaint', 'instrument_test', 'checkout', 'examine', 'doctor_advice',
          'inspection_visit', 'history_illness', 'surgery_record', 'monitor', 'operation_record')
CLAIM_GROUPS = ('diagnostic_clues', 'future_trajectory', 'risk_signals',
                'treatment_path', 'response_pattern', 'outcome_reference')


def read(path):
    return json.loads(path.read_bytes())


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def original_index(cursor):
    @lru_cache(maxsize=None)
    def originals(patient, day):
        cursor.execute(
            'SELECT id,content_sha256,source_info_ids FROM icu_daily_archive '
            'WHERE patient_id=%s AND archive_date=%s', (patient, day))
        archives = cursor.fetchall()
        archive_by_parent = {}
        for archive in archives:
            for parent in json.loads(archive['source_info_ids'] or '[]'):
                archive_by_parent.setdefault(str(parent), []).append(
                    {'id': archive['id'], 'version': archive['content_sha256']})
        if not archive_by_parent:
            return []
        cursor.execute(
            'SELECT info_id,' + ','.join(FIELDS) + ' FROM patient_info '
            'WHERE patient_id=%s AND date=%s ORDER BY info_id', (patient, day))
        return [
            (row['info_id'], field, row[field], archive_by_parent[str(row['info_id'])])
            for row in cursor.fetchall() if str(row['info_id']) in archive_by_parent
            for field in FIELDS if row[field]
        ]
    return originals


def literal_positions(text, originals):
    if len(text.strip()) < 16:
        return []
    positions = []
    for record, field, raw, archives in originals:
        start = raw.find(text)
        if start >= 0:
            positions.append({
                'raw_record_id': record, 'raw_field': field, 'raw_field_sha256': digest(raw),
                'start': start, 'end': start + len(text), 'daily_archive_links': archives,
            })
    return positions


def audit(inventory, cursor, preparation):
    summary = read(inventory / 'summary.json')
    details = inventory / 'details.private.json'
    assert hashlib.sha256(details.read_bytes()).hexdigest() == summary['details_sha256']
    originals = original_index(cursor)
    counts = Counter()
    records = []
    prepared = {}
    traces = Counter((row['trace'], row['slice_file_sha256']) for row in read(details)
                     if row['status'] == 'SUMMARY_SOURCE_BOUND')
    assert sum(traces.values()) == summary['counts']['SUMMARY_SOURCE_BOUND']
    selected_traces = globals().get('SELECTED_TRACES')
    if selected_traces is not None:
        assert set(selected_traces) <= {directory for directory, _ in traces}
        traces = Counter({key: count for key, count in traces.items() if key[0] in selected_traces})
    for (directory, expected_sha), audited_rows in sorted(traces.items()):
        trace = Path(directory)
        path = trace / '05_case_evidence.json'
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected_sha
        slices = read(path)
        assert len(slices) == audited_rows
        timelines = {value['case_id']: value for value in read(trace / 'raw_timelines.json')}
        for item in slices:
            timeline = timelines[item['case_id']]
            events = {event['event_id']: event for event in timeline['events']}
            counts['slice_rows'] += 1
            for group in CLAIM_GROUPS:
                for index, claim in enumerate(item.get(group, [])):
                    counts['claim_rows'] += 1
                    excerpts = {}
                    days = {}
                    for event_id in claim['event_refs']:
                        event = events[event_id]
                        day = datetime.fromisoformat(event['occurred_at']).date()
                        days[day] = originals(timeline['patient_id'], day)
                        for ref in event['source_refs']:
                            if ref['source_id'] in claim['source_refs']:
                                excerpts[(ref['source_id'], day)] = ref['quote']
                    counts['claims_with_linked_original_fields'] += any(days.values())
                    quotes = [{
                        'source_id': source_id, 'date': day.isoformat(), 'sha256': digest(quote),
                        'positions': literal_positions(quote, days[day]),
                    } for (source_id, day), quote in sorted(excerpts.items())]
                    counts['cited_summary_quotes'] += len(quotes)
                    counts['cited_summary_quotes_with_literal_original'] += sum(bool(q['positions']) for q in quotes)
                    clauses = list(dict.fromkeys(part.strip() for part in
                                   re.split(r'[。；\n]+', claim['text']) if part.strip()))
                    positions = [{
                        'sha256': digest(part),
                        'positions': [{'date': day.isoformat(), **position}
                                      for day, documents in sorted(days.items())
                                      for position in literal_positions(part, documents)],
                    } for part in clauses]
                    counts['clauses'] += len(positions)
                    counts['clauses_with_literal_original'] += sum(bool(p['positions']) for p in positions)
                    counts['claims_with_every_clause_literally_located'] += bool(positions) and all(
                        p['positions'] for p in positions)
                    unit_key = digest(json.dumps(
                        [timeline['patient_id'], sorted(day.isoformat() for day in days), claim['text']],
                        ensure_ascii=False))
                    if unit_key not in prepared and any(days.values()):
                        documents = []
                        bindings = {}
                        for day, originals_on_day in sorted(days.items()):
                            for record, field, text, archives in originals_on_day:
                                identifier = f'R{len(documents)+1:03d}'
                                documents.append({'id': identifier, 'date': day.isoformat(),
                                                  'field': field, 'text': text})
                                bindings[identifier] = {
                                    'record_id': record, 'field': field, 'field_sha256': digest(text),
                                    'daily_archive_links': archives,
                                }
                        sample = f'U{len(prepared)+1:03d}'
                        request = {
                            'source_context': {
                                'cited_event_dates': sorted(day.isoformat() for day in days),
                                'time_precision': 'calendar date only',
                            },
                            'clauses': [{'id': f'C{i:03d}', 'text': part}
                                        for i, part in enumerate(clauses, 1)],
                            'original_documents': documents,
                        }
                        private = preparation / (sample + '.private.json')
                        encoded = json.dumps(request, ensure_ascii=False)
                        private.write_text(json.dumps({
                            'request': request, 'bindings': bindings, 'request_sha256': digest(encoded),
                            'trace': directory, 'case_id': item['case_id'], 'group': group,
                            'index': index, 'claim_sha256': digest(claim['text']),
                            'result': {'sample': sample, 'status': 'SOURCE_PREPARED_NOT_REVIEWED'},
                        }, ensure_ascii=False) + '\n')
                        prepared[unit_key] = sample
                        counts['frozen_original_review_inputs'] += 1
                        counts['frozen_inputs_above_24000_chars'] += len(encoded) > 24000
                    records.append({'trace': directory, 'case_id': item['case_id'], 'group': group,
                                    'index': index, 'claim_sha256': digest(claim['text']),
                                    'original_review_input': prepared.get(unit_key),
                                    'cited_summary_quotes': quotes, 'clauses': positions})
    assert counts['slice_rows'] == sum(traces.values())
    if selected_traces is None:
        assert counts['claim_rows'] == summary['counts']['accepted_claim_rows']
    return counts, records


def main():
    os.umask(0o077)
    root = Path(OUTPUT)
    root.mkdir(mode=0o700, exist_ok=False)
    preparation = root / 'prepared'
    preparation.mkdir(mode=0o700)
    settings = dotenv_values('/data/case-experience-engine/.env')
    with pymysql.connect(
        host=settings['CE_SOURCE_DB_HOST'], port=int(settings.get('CE_SOURCE_DB_PORT') or 3306),
        user=settings['CE_SOURCE_DB_USER'], password=settings['CE_SOURCE_DB_PASSWORD'],
        database='chat_history02', connect_timeout=8, read_timeout=40,
        cursorclass=pymysql.cursors.DictCursor,
    ) as db, db.cursor() as cursor:
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        counts, records = audit(Path(INVENTORY), cursor, preparation)
        db.rollback()
    private = root / 'bindings.private.json'
    private.write_text(json.dumps(records, indent=2) + '\n')
    summary = {
        'status': 'VERIFIED_LITERAL_SEARCH', 'counts': dict(counts),
        'bindings_sha256': hashlib.sha256(private.read_bytes()).hexdigest(),
        'prepared_inputs_sha256': hashlib.sha256(json.dumps({
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(preparation.glob('U*.private.json'))
        }, sort_keys=True).encode()).hexdigest(),
        'minimum_literal_chars': 16, 'original_record_semantics_verified': False,
        'historical_availability_verified': False,
        'scope': 'same patient and event date, original fields named by daily archive source pointers',
    }
    (root / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    (preparation / 'summary.json').write_text(json.dumps({
        'status': 'FINISHED', 'units': counts['frozen_original_review_inputs'],
        'prepared_inputs_sha256': summary['prepared_inputs_sha256'],
    }, indent=2) + '\n')
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
