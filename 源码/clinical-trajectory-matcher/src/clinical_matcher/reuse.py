"""Reuse facts only if the entire dated clinical input is identical.

Source snapshot metadata may change independently of the clinical fields. Evidence
is revalidated and rebound to the new parent; vector documents must stay identical.
"""
from collections import Counter
from datetime import datetime
from .config import VALIDATION_VERSION
from .models import ArchiveRow, ExtractedRecord
from .extract import segments, validate_fact
from .retrieval import documents

META = ('parser_version', 'episode_start', 'episode_ambiguous', 'episode_boundary_ranges',
        'temporal_ambiguous', 'projection_warnings', 'time_scope')
SPAN = ('field', 'date', 'start', 'end', 'role', 'time_ambiguous')


def same_input(old, new):
    if old.input_kind != 'summary_day' or new.input_kind != 'summary_day':
        return False
    if (old.record_key, old.case_key, old.patient_id, old.archive_date, old.fields) != (
            new.record_key, new.case_key, new.patient_id, new.archive_date, new.fields):
        return False
    versions=(old.metadata.get('parser_version'),new.metadata.get('parser_version'))
    if versions in {
            ('summary-projection-2', 'summary-projection-3'),
            ('summary-projection-2', 'summary-projection-4'),
            ('summary-projection-3', 'summary-projection-4')}:
        # v3 and v4 record additional omitted spans. These omission entries
        # are not extractor input. Reuse still requires identical source version,
        # clinical fields, every retained span, date, phase and other metadata.
        exclude={'content_hash':True,'metadata':{'parser_version','excluded_spans'}}
        if old.model_dump(exclude=exclude)!=new.model_dump(exclude=exclude):return False
        try:
            for row in (old,new):
                for omitted in row.metadata.get('excluded_spans',[]):
                    a,b=omitted['start'],omitted['end']
                    if not isinstance(a,int) or not isinstance(b,int) or a<0 or b<=a:return False
                    for span in row.metadata.get('segments',[]):
                        if (omitted['field']==span['field'] and
                                a<span['source_end'] and b>span['source_start']):return False
        except (KeyError,TypeError):
            return False
        return True
    if versions in {
            ('summary-projection-1','summary-projection-2'),
            ('summary-projection-1','summary-projection-3'),
            ('summary-projection-1','summary-projection-4')}:
        # Reuse across this migration only for the exact same source snapshot,
        # offsets, dates and metadata. rebind still checks every fact and vector.
        exclude = {'content_hash': True, 'metadata': {'parser_version'}}
        return old.model_dump(exclude=exclude) == new.model_dump(exclude=exclude)
    if any(old.metadata.get(key) != new.metadata.get(key) for key in META):
        return False
    spans = lambda row: [{key: span.get(key) for key in SPAN} for span in row.metadata.get('segments', [])]
    return spans(old) == spans(new)


def rebind(old, new, extraction, configuration):
    if not same_input(old, new):
        raise ValueError('clinical_input_changed')
    if extraction.configuration != configuration or extraction.validation_version != VALIDATION_VERSION:
        raise ValueError('configuration_or_validation_changed')
    if extraction.status not in ('ready', 'partial') or not extraction.facts:
        raise ValueError('no_valid_facts')
    group = [part for parts in segments(new, 7000) for part in parts]
    facts = []
    for fact in extraction.facts:
        data = fact.model_dump(mode='json', exclude={'id', 'record_key', 'archive_date', 'evidence'})
        data.update(field=fact.evidence.field, quote=fact.evidence.quote)
        updated = validate_fact(data, new, group)
        if updated.model_dump(exclude={'evidence'}) != fact.model_dump(exclude={'evidence'}):
            raise ValueError('fact_semantics_changed')
        evidence = updated.evidence
        if evidence.source_content_hash != new.metadata['source_content_hash']:
            raise ValueError('parent_binding_failed')
        if new.fields[evidence.field][evidence.start:evidence.end] != evidence.quote:
            raise ValueError('quote_binding_failed')
        facts.append(updated)
    if documents(facts) != documents(extraction.facts):
        raise ValueError('vector_document_changed')
    return extraction.model_copy(update={'facts': facts, 'record_key': new.record_key})


def reuse_unchanged_facts(store, settings, deadline=None):
    sources = settings.active_sources()
    condition = ''
    args = [settings.fingerprint()]
    if sources:
        condition = " AND JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) IN (" + ','.join(['%s']*len(sources)) + ')'
        args.extend(sources)
    with store.connection() as connection:
        rows = connection.execute('''SELECT r.record_key,r.content_hash,r.payload new_row,
            v.payload old_row,e.payload extraction FROM records r
            JOIN extracts e ON e.record_key=r.record_key AND e.configuration=%s AND e.content_hash<>r.content_hash
            JOIN record_versions v ON v.record_key=e.record_key AND v.content_hash=e.content_hash
            LEFT JOIN extracts current_ex ON current_ex.record_key=r.record_key
              AND current_ex.content_hash=r.content_hash AND current_ex.configuration=e.configuration
            WHERE current_ex.record_key IS NULL
              AND JSON_EXTRACT(r.payload,'$.fields')=JSON_EXTRACT(v.payload,'$.fields')''' + condition, args).fetchall()
    counts = Counter()
    done = set()
    for row in rows:
        if deadline and datetime.now(deadline.tzinfo) >= deadline:
            break
        if row['record_key'] in done:
            continue
        try:
            result = rebind(ArchiveRow.model_validate_json(row['old_row']),
                            ArchiveRow.model_validate_json(row['new_row']),
                            ExtractedRecord.model_validate_json(row['extraction']), settings.fingerprint())
        except (ValueError, TypeError, KeyError):
            counts['rejected'] += 1
            continue
        with store.connection() as connection:
            current = connection.execute('SELECT content_hash FROM records WHERE record_key=%s FOR UPDATE', (row['record_key'],)).fetchone()
            if not current or current['content_hash'] != row['content_hash']:
                counts['changed_during_rebind'] += 1
                continue
            cursor = connection.execute('''INSERT IGNORE INTO extracts(record_key,content_hash,configuration,payload,updated_at)
                VALUES(%s,%s,%s,%s,UTC_TIMESTAMP(6))''', (row['record_key'], row['content_hash'], settings.fingerprint(), result.model_dump_json()))
            counts['inserted'] += cursor.cursor.rowcount
        done.add(row['record_key'])
    return dict(counts)
