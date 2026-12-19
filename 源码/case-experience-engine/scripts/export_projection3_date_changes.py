"""Keep a private clinical before/after CSV on the server; emit only its digest."""
import csv
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.models import ArchiveRow

os.umask(0o077)
root=Path('/data/.ce-remediation-20261111/projection-v3-cutover')
journal=root/'projection-journal-79i5jloj.jsonl'
store=Store(Settings.load(Path('/data/clinical-trajectory-matcher')))
output=root/'clinical_date_changes-verified-v2.private.csv'
count=0
with store.connection() as connection,output.open('x',newline='') as stream:
    writer=csv.DictWriter(stream,fieldnames=['record_key','patient_id','archive_date','before_hash','after_hash',
        'before_fields','after_fields','before_source_spans','after_source_spans','before_excluded_spans','after_excluded_spans'])
    writer.writeheader()
    pointers=[item for line in journal.open() for item in json.loads(line)['before_after']]
    for offset in range(0,len(pointers),250):
        batch=pointers[offset:offset+250]
        selector=' UNION ALL '.join('SELECT ? record_key,? before_hash,? after_hash' for _ in batch)
        sql=('SELECT q.record_key,q.before_hash,q.after_hash,a.payload AS before_payload,b.payload AS after_payload FROM ('+selector+
            ') q JOIN record_versions a ON a.record_key=q.record_key AND a.content_hash=q.before_hash '
            'JOIN record_versions b ON b.record_key=q.record_key AND b.content_hash=q.after_hash '
            "WHERE JSON_EXTRACT(a.payload,'$.fields')<>JSON_EXTRACT(b.payload,'$.fields')")
        rows=connection.execute(sql,tuple(value for item in batch for value in item)).fetchall()
        for item in rows:
            key,old_hash,new_hash,old_payload,new_payload=(item[index] for index in range(5))
            pair=[ArchiveRow.model_validate_json(value) for value in (old_payload,new_payload)]
            old,new=pair
            if old.fields==new.fields:continue
            writer.writerow({'record_key':key,'patient_id':new.patient_id,'archive_date':str(new.archive_date),
                'before_hash':old_hash,'after_hash':new_hash,
                **{prefix+'_fields':json.dumps(row.fields,ensure_ascii=False,sort_keys=True) for prefix,row in [('before',old),('after',new)]},
                **{prefix+'_'+field:json.dumps(row.metadata.get('segments' if field=='source_spans' else field),ensure_ascii=False,sort_keys=True)
                   for prefix,row in [('before',old),('after',new)] for field in ('source_spans','excluded_spans')}})
            count+=1
print(json.dumps({'status':'FINISHED','changed_days':count,'file_mode':oct(output.stat().st_mode&0o777),
    'sha256':hashlib.sha256(output.read_bytes()).hexdigest(),'private_file':str(output),
    'raw_clinical_content_exported_locally':False,'scope':'all clinical field changes from projection2 to projection3'}))
