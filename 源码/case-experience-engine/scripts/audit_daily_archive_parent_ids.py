"""Test whether ICU daily archive source pointers still resolve to upstream rows."""
from collections import Counter
import json
from dotenv import dotenv_values
import pymysql

env=dotenv_values('/data/case-experience-engine/.env')
db=pymysql.connect(host=env['CE_SOURCE_DB_HOST'],port=int(env.get('CE_SOURCE_DB_PORT') or 3306),
    user=env['CE_SOURCE_DB_USER'],password=env['CE_SOURCE_DB_PASSWORD'],
    database='chat_history02',connect_timeout=8,read_timeout=35)
counts=Counter()
samples=[]
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    cursor.execute("""SELECT patient_id,archive_date,source_info_ids,source_row_count FROM icu_daily_archive
        ORDER BY SHA2(CONCAT('daily-parent-audit:',id),256) LIMIT 200""")
    for patient,date,pointers,expected in cursor.fetchall():
        counts['sampled_archives']+=1
        ids=json.loads(pointers) if isinstance(pointers,(str,bytes)) else pointers
        if not isinstance(ids,list) or any(type(x) is not int and not
                (isinstance(x,str) and x.isascii() and x.isdecimal() and len(x)<=20) for x in ids):
            counts['unsupported_pointer_shape']+=1
            continue
        if not ids:
            counts['without_parent_ids']+=1
            continue
        samples.append((patient,date,[int(i) for i in ids],expected))
    all_ids=sorted({i for _,_,ids,_ in samples for i in ids})
    parents={}
    for offset in range(0,len(all_ids),500):
        group=all_ids[offset:offset+500]
        cursor.execute('SELECT info_id,patient_id,date FROM patient_info WHERE info_id IN ('+
                       ','.join(['%s']*len(group))+')',group)
        parents.update({i:(patient,date) for i,patient,date in cursor.fetchall()})
    for patient,date,ids,expected in samples:
        counts['pointers']+=len(ids)
        counts['resolved_pointers']+=sum(i in parents for i in ids)
        counts['different_patient_pointers']+=sum(i in parents and parents[i][0]!=patient for i in ids)
        counts['same_patient_other_date_pointers']+=sum(i in parents and parents[i][0]==patient and
                                                       parents[i][1]!=date for i in ids)
        counts['same_patient_later_date_pointers']+=sum(i in parents and parents[i][0]==patient and
                                                       parents[i][1] is not None and parents[i][1]>date for i in ids)
        counts['exact_patient_and_date_pointers']+=sum(parents.get(i)==(patient,date) for i in ids)
        counts['fully_bound_archives']+=len(ids)==expected and all(parents.get(i)==(patient,date) for i in ids)
    db.rollback()
print(json.dumps({'counts':dict(counts),'scope':'daily archive pointers to patient_info rows only',
    'database_writes':False},indent=2))
