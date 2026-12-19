"""Compare documented patient keys across server sources; never export IDs."""
import json
from dotenv import dotenv_values
import pymysql

env=dotenv_values('/data/case-experience-engine/.env')
sources={
    'original':'medical_records.medical_records',
    'daily':'chat_history02.patient_info',
    'archive':'chat_history02.icu_daily_archive',
    'summary':'chat_history02.icu_disease_summary',
    'prior_summary_versions':'chat_history02.patient_summary_versions',
}
db=pymysql.connect(host=env['CE_SOURCE_DB_HOST'],port=int(env.get('CE_SOURCE_DB_PORT') or 3306),
    user=env['CE_SOURCE_DB_USER'],password=env['CE_SOURCE_DB_PASSWORD'],
    database='medical_records',connect_timeout=8,read_timeout=35)
keys={}
counts={}
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    for name,table in sources.items():
        cursor.execute(f'SELECT patient_id,COUNT(*) FROM {table} WHERE patient_id IS NOT NULL GROUP BY patient_id')
        rows=cursor.fetchall()
        keys[name]={str(pid) for pid,_ in rows}
        counts[name]={'patient_keys':len(keys[name]),'rows':sum(n for _,n in rows),
                      'keys_with_multiple_rows':sum(n>1 for _,n in rows)}
    cursor.execute("""SELECT COUNT(*) FROM information_schema.key_column_usage
        WHERE table_schema IN ('medical_records','chat_history02')
        AND referenced_table_name IS NOT NULL AND column_name REGEXP 'patient|visit|admission|stay|encounter'""")
    foreign_keys=cursor.fetchone()[0]
    db.rollback()
print(json.dumps({'sources':counts,'overlap_with_current_summary':{
    name:len(identifiers&keys['summary']) for name,identifiers in keys.items() if name!='summary'},
    'declared_identity_foreign_keys':foreign_keys,
    'scope':'exact patient key equality, not verified person or admission mapping',
    'database_writes':False},indent=2))
