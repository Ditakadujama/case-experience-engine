"""Read-only deterministic source-link audit; output contains no clinical text.

Run on the authorized server. This checks record identity/existence, not the
medical meaning of derived assertions or historical availability.
"""
import hashlib
import json
from dotenv import dotenv_values
import pymysql


def audit(env_path='/data/case-experience-engine/.env', sample_size=50):
    config=dotenv_values(env_path)
    connection=pymysql.connect(host=config['CE_SOURCE_DB_HOST'],
        port=int(config.get('CE_SOURCE_DB_PORT',3306)),user=config['CE_SOURCE_DB_USER'],
        password=config['CE_SOURCE_DB_PASSWORD'],database=config['CE_SOURCE_DB_NAME'],
        connect_timeout=8,read_timeout=25)
    records=[]
    try:
        with connection.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
            cursor.execute("SELECT id,patient_id,archive_date,source_info_ids,source_row_count FROM icu_daily_archive ORDER BY SHA2(CONCAT('audit-20261110-',id),256) LIMIT %s",(sample_size,))
            for key,patient,day,raw,declared in cursor.fetchall():
                entry={'sample_ref':hashlib.sha256(('daily:'+str(key)).encode()).hexdigest(),
                       'declared_source_rows':declared}
                try:
                    ids=json.loads(raw)
                    if not isinstance(ids,list) or not ids or any(not isinstance(x,(str,int)) for x in ids):
                        raise ValueError('invalid_source_ids')
                    placeholders=','.join(['%s']*len(ids))
                    cursor.execute('SELECT info_id,patient_id,date FROM patient_info WHERE info_id IN ('+placeholders+')',ids)
                    found=cursor.fetchall()
                    entry.update(source_ids=len(ids),unique_source_ids=len(set(map(str,ids))),
                        found_source_rows=len(found),same_patient=all(str(r[1])==str(patient) for r in found),
                        same_day=all(str(r[2])[:10]==str(day)[:10] for r in found))
                    entry['link_complete']=len(found)==len(set(map(str,ids))) and entry['same_patient']
                except (ValueError,TypeError):
                    entry.update(link_complete=False,error='invalid_source_ids')
                records.append(entry)
        return {'sample_size':len(records),'selection':'SHA256(audit-20261110- + daily row id), first 50',
                'complete_links':sum(r['link_complete'] for r in records),'records':records,
                'limitations':['原记录存在和患者一致不证明摘要断言得到原文语义支持。',
                               '本检查不证明首次可获知时间，不替代50条经验断言四级回源核验。']}
    finally:
        connection.rollback();connection.close()


if __name__=='__main__':
    print(json.dumps(audit(),ensure_ascii=False,indent=2,default=str))
