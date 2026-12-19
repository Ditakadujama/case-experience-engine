"""Compare active stored ICU summary projections with the candidate parser, read only."""
import argparse
import base64
import json
from pathlib import Path

from direct_server_check import execute

REMOTE = """
import base64
from collections import Counter
from pathlib import Path
import hashlib, json, sys, types
import pymysql

sys.path.insert(0, '/data/clinical-trajectory-matcher/src')
from clinical_matcher.config import Settings
from clinical_matcher.models import ArchiveRow, ExtractedRecord
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')

candidate = types.ModuleType('clinical_matcher._candidate_projection')
exec(compile(base64.b64decode(PARSER), '<candidate projection>', 'exec'), candidate.__dict__)
reuse = types.ModuleType('clinical_matcher._candidate_reuse')
exec(compile(base64.b64decode(REUSE), '<candidate reuse>', 'exec'), reuse.__dict__)
s = Settings.load(Path('/data/clinical-trajectory-matcher'))
db = pymysql.connect(host=s.state_db_host, port=s.state_db_port, user=s.state_db_user,
    password=s.state_db_password, database=s.state_db_name, connect_timeout=8, read_timeout=25)
configuration = s.fingerprint()
counts = Counter()
versions = Counter()
rejections = Counter()
last = ''
with db, db.cursor() as q:
    q.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    q.execute('SELECT COUNT(*) FROM summary_heads')
    denominator = q.fetchone()[0]
    while True:
        q.execute('''SELECT h.parent_key,v.payload FROM summary_heads h LEFT JOIN record_versions v
            ON v.record_key=h.record_key AND v.content_hash=h.content_hash
            WHERE h.parent_key>%s ORDER BY h.parent_key LIMIT 50''', (last,))
        page = q.fetchall()
        if not page: break
        keys = [key for key, _ in page]
        placeholders = ','.join(['%s'] * len(keys))
        q.execute('''SELECT m.parent_key,r.record_key,r.payload,
            e.payload
            FROM summary_members m JOIN records r ON r.record_key=m.record_key
            LEFT JOIN extracts e ON e.record_key=r.record_key AND e.content_hash=r.content_hash
                AND e.configuration=%s WHERE m.parent_key IN (''' + placeholders + ')',
            (configuration, *keys))
        old_groups = {key: {} for key in keys}
        for key, record_key, payload, extraction in q.fetchall():
            old_groups[key][record_key] = (ArchiveRow.model_validate_json(payload), extraction)
        for key, raw in page:
            counts['heads_scanned'] += 1
            old = old_groups[key]
            counts['stored_days'] += len(old)
            versions.update(str(row.metadata.get('parser_version')) for row, _ in old.values())
            if raw is None:
                counts['missing_snapshot'] += 1
                continue
            try:
                new = {row.record_key: row for row in candidate.project_summary(ArchiveRow.model_validate_json(raw))}
            except ValueError:
                counts['invalid_snapshot'] += 1
                continue
            counts['candidate_days'] += len(new)
            counts['added_days'] += len(new.keys() - old.keys())
            counts['removed_days'] += len(old.keys() - new.keys())
            changed = new.keys() != old.keys()
            for record_key in new.keys() & old.keys():
                before, extraction = old[record_key]
                status = json.loads(extraction).get('status') if extraction else None
                after = new[record_key]
                if before.content_hash == after.content_hash:
                    kind = 'identical'
                else:
                    exclude = {'content_hash': True, 'metadata': {'parser_version'}}
                    equal = before.model_dump(exclude=exclude) == after.model_dump(exclude=exclude)
                    kind = 'parser_version_only' if equal else 'payload_changed'
                changed |= kind == 'payload_changed'
                counts[kind] += 1
                counts[kind + '_extract_' + (status if status in ('ready','partial','failed') else 'other_or_missing')] += 1
                if kind != 'identical' and status in ('ready', 'partial'):
                    try:
                        reuse.rebind(before, after, ExtractedRecord.model_validate_json(extraction), configuration)
                    except (ValueError, TypeError, KeyError) as exc:
                        safe_reasons = {
                            'clinical_input_changed', 'configuration_or_validation_changed',
                            'no_valid_facts', 'fact_semantics_changed', 'parent_binding_failed',
                            'quote_binding_failed', 'vector_document_changed',
                        }
                        reason = str(exc)
                        rejections[reason if reason in safe_reasons else type(exc).__name__] += 1
                        counts[kind + '_rebind_rejected'] += 1
                    else:
                        counts[kind + '_rebind_passed'] += 1
            counts['heads_with_payload_changes'] += int(changed)
        last = page[-1][0]
    db.rollback()
print(json.dumps({'candidate_parser': candidate.PARSER_VERSION, 'active_summary_heads': denominator,
    'parser_sha256': hashlib.sha256(base64.b64decode(PARSER)).hexdigest(),
    'reuse_sha256': hashlib.sha256(base64.b64decode(REUSE)).hexdigest(),
    'stored_versions': dict(versions), 'counts': dict(counts), 'rejections': dict(rejections)}, indent=2))
"""


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('parser_source', type=Path)
    parser.add_argument('reuse_source', type=Path)
    args = parser.parse_args()
    encoded = base64.b64encode(args.parser_source.read_bytes()).decode()
    reuse = base64.b64encode(args.reuse_source.read_bytes()).decode()
    output = execute(f'PARSER = {encoded!r}\nREUSE = {reuse!r}\n' + REMOTE, timeout=240)
    if output.startswith('CHECK_FAILED:'):
        raise SystemExit(output)
    print(json.dumps(json.loads(output), indent=2))
