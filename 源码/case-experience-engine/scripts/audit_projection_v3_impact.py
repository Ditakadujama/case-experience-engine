"""Compare active source snapshots under projection v2/v3 without DB writes."""
from collections import Counter
import csv
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pymysql

directory=Path(__file__).parent
sys.path.insert(0,STAGE+'/src')
from clinical_matcher.config import Settings
from clinical_matcher.models import ArchiveRow
from clinical_matcher.summary import project_summary, PARSER_VERSION
from clinical_matcher.reuse import same_input
live=Path('/data/clinical-trajectory-matcher')
spec=importlib.util.spec_from_file_location('clinical_matcher.impact_legacy_summary',live/'src/clinical_matcher/summary.py')
legacy=importlib.util.module_from_spec(spec)
spec.loader.exec_module(legacy)
assert legacy.PARSER_VERSION=='summary-projection-2' and PARSER_VERSION=='summary-projection-3'
settings=Settings.load(live)
counts=Counter();affected=set()
db=pymysql.connect(host=settings.state_db_host,port=settings.state_db_port,
    user=settings.state_db_user,password=settings.state_db_password,database=settings.state_db_name,
    connect_timeout=8,read_timeout=45)


def run():
    target=directory/'day_changes.private.csv'
    with db,db.cursor() as cursor,target.open('x',newline='') as output:
        target.chmod(0o600)
        writer=csv.DictWriter(output,fieldnames=['parent_group','record_key','archive_date','change',
            'old_hash','new_hash','clinical_fields_changed','exact_reuse_candidate','extract_status','saved_facts'])
        writer.writeheader()
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        last=''
        while True:
            cursor.execute('''SELECT h.parent_key,v.payload FROM summary_heads h JOIN record_versions v
                ON v.record_key=h.record_key AND v.content_hash=h.content_hash
                WHERE h.parent_key>%s AND JSON_UNQUOTE(JSON_EXTRACT(v.payload,'$.source'))=%s
                ORDER BY h.parent_key LIMIT 25''',(last,settings.active_sources()[0]))
            parents=cursor.fetchall()
            if not parents:break
            for group,payload in parents:
                last=group
                raw=ArchiveRow.model_validate_json(payload)
                before={row.record_key:row for row in legacy.project_summary(raw)}
                after={row.record_key:row for row in project_summary(raw)}
                cursor.execute('''SELECT r.record_key,r.content_hash,
                    JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.status')),JSON_LENGTH(e.payload,'$.facts')
                    FROM summary_members m JOIN records r ON r.record_key=m.record_key
                    LEFT JOIN extracts e ON e.record_key=r.record_key AND e.content_hash=r.content_hash
                        AND e.configuration=%s WHERE m.parent_key=%s''',(settings.fingerprint(),group))
                active={key:(digest,status,facts or 0) for key,digest,status,facts in cursor.fetchall()}
                if set(active)!=set(before) or any(active[key][0]!=row.content_hash for key,row in before.items()):
                    counts['baseline_projection_mismatch_groups']+=1
                counts['source_groups']+=1
                counts['before_days']+=len(before);counts['after_days']+=len(after)
                for key in sorted(set(before)|set(after)):
                    old,new=before.get(key),after.get(key)
                    status,facts=(active[key][1],active[key][2]) if key in active else (None,0)
                    change='ADDED' if old is None else 'REMOVED' if new is None else 'RETAINED'
                    fields_changed=old is None or new is None or old.fields!=new.fields
                    reusable=bool(old and new and same_input(old,new))
                    counts['days_'+change.lower()]+=1
                    counts['days_clinical_fields_changed']+=fields_changed
                    counts['days_exact_reuse_candidates']+=reusable
                    if facts:
                        counts['previously_extracted_days']+=1
                        if not reusable:
                            counts['extracted_days_not_exact_reuse_candidates']+=1
                            counts['facts_on_nonreusable_days']+=facts
                            affected.add(old.case_key)
                        if fields_changed:
                            counts['extracted_days_with_changed_clinical_fields']+=1
                            counts['facts_on_changed_clinical_days']+=facts
                    writer.writerow({'parent_group':group,'record_key':key,
                        'archive_date':str((new or old).archive_date),'change':change,
                        'old_hash':old.content_hash if old else '', 'new_hash':new.content_hash if new else '',
                        'clinical_fields_changed':fields_changed,'exact_reuse_candidate':reusable,
                        'extract_status':status or 'pending','saved_facts':facts})
                if counts['source_groups']%250==0:
                    output.flush()
                    print(json.dumps({'status':'RUNNING','counts':dict(counts)}),flush=True)
        db.rollback()
    print(json.dumps({'status':'FINISHED','counts':dict(counts),
        'cases_with_nonreusable_saved_facts':len(affected),'candidate_stage':STAGE,
        'baseline_parser':legacy.PARSER_VERSION,'candidate_parser':PARSER_VERSION,
        'private_csv_sha256':hashlib.sha256(target.read_bytes()).hexdigest(),
        'scope':'active immutable source heads; exact reuse is a candidate, every fact still needs revalidation',
        'database_writes':False}),flush=True)


try:
    run()
except Exception as exc:
    print(json.dumps({'status':'FAILED','type':type(exc).__name__,'counts':dict(counts)}),flush=True)
