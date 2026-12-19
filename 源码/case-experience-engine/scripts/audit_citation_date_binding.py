"""Trace the final answer's case citations to summary sections and same-day originals.

Deterministic checks only: quote offsets, section-heading date versus event date,
and whether each number/unit in the cited statement appears in that day's original
notes. No model judgement is made here; semantic support is recorded separately.
"""
import argparse
from collections import Counter
import hashlib
import json
import re
from pathlib import Path
import sys

from dotenv import dotenv_values
import pymysql

FIELDS = ('chief_complaint', 'instrument_test', 'checkout', 'examine', 'doctor_advice',
          'inspection_visit', 'history_illness', 'surgery_record', 'monitor', 'operation_record')
HEAD = re.compile(r'(?m)^[ \t]*(\d{4}-\d{2}-\d{2})[ \t]*[：:]')
CITE = re.compile(r'([A-Z]{2}\d{12})/([a-z_]+)/(\d+)')
QUANTITY = re.compile(
    r'(?<![\d.])(\d+(?:\.\d+)?)\s*'
    r'(mg/L|g/L|mg/dL|g/dL|mmol/L|μmol/L|umol/L|U/L|ng/mL|μg/L|ug/L|pg/mL|mmHg|'
    r'℃|°C|次/分|×10\^?9/L|×10\^?12/L|%|mL|ml|L/min|μg/kg/min|ug/kg/min|mg/h|U/min)')
FULL_DATE = re.compile(r'(20\d{2}-\d{2}-\d{2})')
SHORT_DATE = re.compile(r'(?<![\d.])(\d{2}-\d{2})(?![\d-])')
STATUS = re.compile(r'未|无|停用|停止|计划|拟|复查|较前|持续|仍')


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def normalize(value):
    return (value.replace('μ', 'u').replace('µ', 'u').replace('°', '')
            .replace(' ', '').replace('　', '').lower())


class Source:
    def __init__(self, env_path):
        config = dotenv_values(env_path)
        self.summary_table = config.get('CE_SOURCE_TABLE', 'icu_disease_summary')
        assert re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', self.summary_table)
        self.connection = pymysql.connect(
            host=config['CE_SOURCE_DB_HOST'], port=int(config.get('CE_SOURCE_DB_PORT', 3306)),
            user=config['CE_SOURCE_DB_USER'], password=config['CE_SOURCE_DB_PASSWORD'],
            database=config['CE_SOURCE_DB_NAME'], charset='utf8mb4', connect_timeout=10,
            read_timeout=30, cursorclass=pymysql.cursors.DictCursor)
        self.cursor = self.connection.cursor()

    def summary_row(self, record_id):
        self.cursor.execute(f'SELECT id,patient_id,summary_through_date,generated_at,'
                            f'post_transfer_condition,transfer_exam_results FROM {self.summary_table} WHERE id=%s',
                            (record_id,))
        return self.cursor.fetchone()

    def same_day_originals(self, patient, day):
        self.cursor.execute('SELECT id,content_sha256,source_info_ids FROM icu_daily_archive '
                            'WHERE patient_id=%s AND archive_date=%s', (patient, day))
        parents = {}
        for archive in self.cursor.fetchall():
            for parent in json.loads(archive['source_info_ids'] or '[]'):
                parents.setdefault(str(parent), []).append(archive['id'])
        if not parents:
            return [], []
        self.cursor.execute('SELECT info_id,date,' + ','.join(FIELDS) + ' FROM patient_info '
                            'WHERE patient_id=%s AND date=%s ORDER BY info_id', (patient, day))
        rows = self.cursor.fetchall()
        documents = []
        for row in rows:
            if str(row['info_id']) not in parents:
                continue
            for field in FIELDS:
                if row[field]:
                    documents.append({'id': f"{row['info_id']}.{field}", 'field': field,
                                      'date': str(row['date']), 'text': row[field]})
        return documents, [r['info_id'] for r in rows if str(r['info_id']) in parents]

    def previous_values(self, patient, day):
        self.cursor.execute('SELECT info_id,date,' + ','.join(FIELDS) + ' FROM patient_info '
                            'WHERE patient_id=%s AND date<%s ORDER BY date DESC LIMIT 6', (patient, day))
        return self.cursor.fetchall()


def section_heading(text, start):
    """Heading date that owns this offset, or None when the offset precedes any heading."""
    heading = None
    for match in HEAD.finditer(text):
        if match.start() > start:
            break
        heading = match
    return heading


def audit_unit(unit, source):
    event = unit['events'][0]
    date = event['occurred_at'][:10]
    refs = []
    heading_checks = []
    for ref in event.get('source_refs', []):
        row = source.summary_row(ref['record_id'])
        text = (row or {}).get(ref['field']) or ''
        start, end = ref.get('source_start'), ref.get('source_end')
        quote_ok = (isinstance(start, int) and isinstance(end, int)
                    and text[start:end] == ref['quote'])
        heading = section_heading(text, start)
        heading_date = heading[1] if heading else None
        heading_checks.append({'field': ref['field'], 'record_id': ref['record_id'],
                               'source_start': start, 'source_end': end,
                               'quote_matches_offsets': quote_ok,
                               'quote_sha256': digest(ref['quote']),
                               'summary_version': ref.get('version'),
                               'section_heading_date': heading_date,
                               'event_date': date,
                               'date_conflict': bool(heading_date and heading_date != date)})
        refs.append(ref)
    originals, source_ids = source.same_day_originals(unit['case_id'], date)
    blob = normalize('\n'.join(document['text'] for document in originals))
    prior_rows = source.previous_values(unit['case_id'], date)
    prior_dates = [str(row['date']) for row in prior_rows]
    prior_blob = normalize('\n'.join((row[field] or '') for row in prior_rows for field in FIELDS))

    quantities = []
    for match in QUANTITY.finditer(unit['text']):
        value, unit_text = match.group(1), match.group(2)
        present = normalize(value + unit_text) in blob
        bare_value = re.search(r'(?<![\d.])' + re.escape(value) + r'(?![\d.])', blob) is not None
        quantities.append({'value': value, 'unit': unit_text,
                           'found_with_unit_same_day': present,
                           'value_present_with_other_or_no_unit': bare_value and not present})
    dates_in_text = [{'value': value, 'found_in_same_day_originals': value in blob}
                     for value in FULL_DATE.findall(unit['text'])]
    status_terms = sorted(set(STATUS.findall(unit['text'])))
    matched = sum(q['found_with_unit_same_day'] for q in quantities)
    verdict = ('NO_QUANTITY' if not quantities else
               'ALL_QUANTITIES_FOUND' if matched == len(quantities) else
               'PARTIAL' if matched else 'NONE_FOUND')
    return {'unit_id': unit['id'], 'case_id': unit['case_id'], 'category': unit['category'],
            'event_date': date, 'anchor_time': unit['anchor_time'],
            'unit_text': unit['text'], 'source_support': unit.get('source_support'),
            'event_refs': event.get('event_id'), 'references': heading_checks,
            'same_day_original_documents': len(originals),
            'same_day_original_info_ids': source_ids,
            'quantities': quantities, 'quantities_found': matched, 'quantities_total': len(quantities),
            'dates_in_text': dates_in_text, 'status_terms': status_terms,
            'prior_record_dates': prior_dates,
            'prior_value_support': {
                f"{q['value']}{q['unit']}": normalize(q['value']) in prior_blob for q in quantities},
            'comparison_terms': [term for term in ('较前日', '较昨日', '较前') if term in unit['text']],
            'literal_verdict': verdict}


def units_from_claims(run, trace, case_id):
    """Rebuild unit-like records for every claim of one case in a replay trace."""
    claims = [claim for case in read(trace / '05_case_evidence.json') if case['case_id'] == case_id
              for field in ('future_trajectory', 'risk_signals', 'diagnostic_clues',
                            'treatment_path', 'response_pattern', 'outcome_reference')
              for claim in case.get(field, [])]
    timelines = {timeline['case_id']: timeline for timeline in read(trace / 'raw_timelines.json')}
    events = {event['event_id']: event for event in timelines[case_id]['events']}
    units = []
    for index, claim in enumerate(claims):
        bound = [events[ref] for ref in claim.get('event_refs', []) if ref in events]
        if not bound:
            continue
        units.append({'id': f'{case_id}/evidence_claim/{index}',
                      'case_id': case_id, 'category': 'evidence_claim',
                      'anchor_time': None, 'text': claim.get('text', ''),
                      'events': [{'event_id': event['event_id'],
                                  'occurred_at': event['occurred_at'],
                                  'source_refs': event['source_refs']} for event in bound]})
    return units


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--case', help='audit every evidence claim of one case instead of answer citations')
    parser.add_argument('--env', type=Path,
                        default=(Path(__file__).resolve().parents[1] / '.env'
                                 if (Path(__file__).resolve().parents[1] / '.env').exists()
                                 else Path('/data/case-experience-engine/.env')))
    args = parser.parse_args()
    answer_path, = list((args.run).glob('LQ*_AUTO/answer.private.json'))
    answer = read(answer_path)
    trace = args.run / 'traces' / answer['trace_id']
    final = read(trace / '13_final_answer.json')
    bundle = read(trace / '10_final_input.json').get('CASE_EXPERIENCE') or {'case_evidence_units': []}
    units = {unit['id']: unit for unit in bundle['case_evidence_units']}
    if args.case:
        selected = units_from_claims(args.run, trace, args.case)
        cited = [unit['id'] for unit in selected]
        targets = selected
    else:
        cited = []
        for case, group, index in dict.fromkeys(CITE.findall(final['answer'])):
            identifier = f'{case}/{group}/{index}'
            if identifier not in cited:
                cited.append(identifier)
        targets = [units[identifier] for identifier in cited if identifier in units]
    source = Source(args.env)
    rows = [audit_unit(unit, source) for unit in targets]
    missing = [identifier for identifier in cited if identifier not in units]
    counts = Counter(row['literal_verdict'] for row in rows)
    conflicts = [row['unit_id'] for row in rows
                 if any(ref['date_conflict'] for ref in row['references'])]
    report = {'status': 'FINISHED',
              'run': str(args.run), 'trace_id': answer['trace_id'],
              'answer_sha256': digest(final['answer']),
              'mode': 'evidence_claims' if args.case else 'answer_citations',
              'audited_case': args.case,
              'bundle_units': len(units), 'cited_units': cited,
              'cited_units_missing_from_bundle': missing,
              'date_conflicts': conflicts,
              'literal_verdicts': dict(counts),
              'scope': ('deterministic value/unit/date/offset checks against the cited summary '
                        'section and that day\'s linked original fields; semantic support is not judged here'),
              'units': rows}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({key: report[key] for key in
                      ('status', 'mode', 'bundle_units', 'cited_units', 'date_conflicts', 'literal_verdicts')},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
