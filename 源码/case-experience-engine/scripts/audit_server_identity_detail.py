"""Inspect identity hints and access configuration without exporting patient data."""
from collections import Counter
import json
from pathlib import Path
import re
import subprocess

from dotenv import dotenv_values
import pymysql

env=dotenv_values('/data/case-experience-engine/.env')
labels={
    'admission_number':r'住院(?:号|号码|编号|ID)|病案号',
    'encounter_number':r'就诊(?:号|编号|ID)',
    'admission_count':r'住院次数|第\s*\d+\s*次住院',
    'icu_stay_number':r'入科(?:号|编号|ID)|ICU\s*(?:stay[_ ]?id|入科编号)',
    'admission_date':r'入院(?:时间|日期)',
}
db=pymysql.connect(host=env['CE_SOURCE_DB_HOST'],port=int(env.get('CE_SOURCE_DB_PORT') or 3306),
    user=env['CE_SOURCE_DB_USER'],password=env['CE_SOURCE_DB_PASSWORD'],
    database='medical_records',connect_timeout=8,read_timeout=35)
counts=Counter()
patients=set()
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    cursor.execute('SELECT COUNT(*),COUNT(DISTINCT patient_id) FROM medical_records')
    raw_rows,patient_keys=cursor.fetchone()
    cursor.execute("""SELECT patient_id, patient_info FROM medical_records
        WHERE patient_info IS NOT NULL AND LENGTH(patient_info)>0
        ORDER BY id LIMIT 20000""")
    for patient,info in cursor:
        if patient in patients:continue
        patients.add(patient)
        counts.update(key for key,pattern in labels.items() if re.search(pattern,info,re.I))
        if len(patients)==1000:break
    cursor.execute("""SELECT COUNT(*),SUM(span>=90),SUM(span>=365) FROM
        (SELECT DATEDIFF(MAX(visit_date),MIN(visit_date)) span
         FROM medical_records WHERE visit_date>'1900-01-01' GROUP BY patient_id) dates""")
    spans,span90,span365=cursor.fetchone()
    db.rollback()

roots=['/data/sepsis_ai','/data/case-processing/data_migrate','/data/case-experience-gateway']
patterns={
    'identity':r'住院号|住院次数|就诊号|admission_id|encounter_id|icu_stay_id',
    'access':r'login_required|auth_required|HTTPBearer|OAuth2|permission_required|user_roles|check_password|auth_request|auth_basic',
}
files={}
for root in roots:
    matches={label:[] for label in patterns}
    directory=Path(root)
    if directory.is_dir():
        for path in directory.rglob('*'):
            if path.suffix not in {'.py','.conf','.sql'} or not path.is_file():continue
            if set(path.relative_to(directory).parts)&{'.venv','venv','node_modules','.git','site-packages'}:continue
            if path.stat().st_size>500000:continue
            value=path.read_text(errors='replace')
            for label,pattern in patterns.items():
                if re.search(pattern,value,re.I):
                    matches[label].append(str(path.relative_to(directory)))
    files[root]={label:sorted(names)[:30] for label,names in matches.items()}
print(json.dumps({'original_record_rows':raw_rows,'distinct_database_patient_keys':patient_keys,
    'patient_info_keys_sampled':len(patients),'label_hits':dict(counts),
    'dated_keys':int(spans),'keys_spanning_at_least_90_days':int(span90 or 0),
    'keys_spanning_at_least_365_days':int(span365 or 0),
    'source_file_matches':files,'database_writes':False},ensure_ascii=False))
