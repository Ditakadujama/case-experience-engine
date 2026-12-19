"""Read-only literal day/parent-version binding audit, not clinical adjudication."""
from collections import Counter
import json
from pathlib import Path
import sys

import pymysql

live=Path('/data/clinical-trajectory-matcher')
sys.path.insert(0,str(live/'src'))
from clinical_matcher.config import Settings, VALIDATION_VERSION
from clinical_matcher.models import ArchiveRow, ExtractedRecord

settings=Settings.load(live)
sources=settings.active_sources()
assert sources
options=dict(host=settings.state_db_host,port=settings.state_db_port,user=settings.state_db_user,
    password=settings.state_db_password,database=settings.state_db_name,connect_timeout=8,read_timeout=45)
counts=Counter();errors=Counter();parents={}
with pymysql.connect(**options) as db,pymysql.connect(**options) as parent_db:
    with db.cursor(pymysql.cursors.SSCursor) as cursor,parent_db.cursor() as parent_cursor:
        parent_cursor.execute('START TRANSACTION READ ONLY')
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        cursor.execute('''SELECT r.record_key,r.payload,e.payload FROM records r JOIN extracts e
            ON e.record_key=r.record_key AND e.content_hash=r.content_hash AND e.configuration=%s
            WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) IN ('''+','.join(['%s']*len(sources))+') ORDER BY r.case_key,r.archive_date,r.record_key',
            [settings.fingerprint(),*sources])
        for key,payload,saved in cursor:
            row=ArchiveRow.model_validate_json(payload)
            extraction=ExtractedRecord.model_validate_json(saved)
            counts['current_extracted_days']+=1
            counts['days_with_facts']+=bool(extraction.facts)
            if extraction.validation_version!=VALIDATION_VERSION:errors['validation_version']+=1
            parent_key=(row.metadata.get('source_record_key'),row.metadata.get('source_content_hash'))
            if parent_key not in parents:
                parent_cursor.execute('SELECT payload FROM record_versions WHERE record_key=%s AND content_hash=%s',parent_key)
                found=parent_cursor.fetchone()
                parents[parent_key]=ArchiveRow.model_validate_json(found[0]) if found else None
            parent=parents[parent_key]
            for fact in extraction.facts:
                counts['facts']+=1
                evidence=fact.evidence
                if fact.record_key!=key or fact.archive_date!=row.archive_date:errors['fact_day_identity']+=1
                if evidence.record_key!=key or evidence.content_hash!=row.content_hash:errors['day_version_binding']+=1
                if (evidence.source_record_key,evidence.source_content_hash)!=parent_key:errors['parent_version_binding']+=1
                text=row.fields.get(evidence.field)
                if not isinstance(text,str) or text[evidence.start:evidence.end]!=evidence.quote:
                    errors['day_quote_position']+=1
                else:counts['exact_day_quotes']+=1
                original=parent.fields.get(evidence.field) if parent else None
                if (not isinstance(original,str) or evidence.source_start is None or evidence.source_end is None
                        or original[evidence.source_start:evidence.source_end]!=evidence.quote):
                    errors['parent_quote_position']+=1
                else:counts['exact_parent_quotes']+=1
        db.rollback();parent_db.rollback()
print(json.dumps({'status':'OK' if not errors else 'FAILED','counts':dict(counts),'errors':dict(errors),
    'parent_snapshots_checked':len(parents),'database_writes':False,
    'scope':'summary snapshot to projected day to extracted fact; not original clinical record semantics or experience claims'},indent=2))
