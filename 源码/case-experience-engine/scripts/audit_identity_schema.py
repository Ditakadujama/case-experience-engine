"""Find documented identity columns in accessible clinical schemas, read only."""
import json
from pathlib import Path
from dotenv import dotenv_values
import pymysql

settings=dotenv_values('/data/case-experience-engine/.env')
db=pymysql.connect(host=settings['CE_SOURCE_DB_HOST'],port=int(settings.get('CE_SOURCE_DB_PORT') or 3306),
    user=settings['CE_SOURCE_DB_USER'],password=settings['CE_SOURCE_DB_PASSWORD'],
    database=settings['CE_SOURCE_DB_NAME'],connect_timeout=8,read_timeout=25)
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION READ ONLY')
    cursor.execute("""SELECT table_schema,table_name,column_name,column_type,column_comment
        FROM information_schema.columns
        WHERE table_schema NOT IN ('mysql','sys','performance_schema','information_schema')
          AND (table_schema=%s OR table_name REGEXP 'patient|admission|encounter|icu|hospital|medical_record')
          AND column_name REGEXP '(^|_)(encounter|visit|stay|admission|hospitalization|inpatient|icu_stay|case_no)(_|$)|住院|就诊|入院'
        ORDER BY table_schema,table_name,ordinal_position LIMIT 200""",
        (settings['CE_SOURCE_DB_NAME'],))
    columns=[{'schema':schema,'table':table,'column':column,'type':datatype,'comment':comment}
             for schema,table,column,datatype,comment in cursor.fetchall()]
    cursor.execute("""SELECT table_name,column_name,column_type,column_comment FROM information_schema.columns
        WHERE table_schema=%s AND table_name IN ('icu_disease_summary','patient_info','icu_daily_archive','patient_summary_versions')
          AND column_name REGEXP 'patient_id|(^id$)|admit|discharge|date|created|updated|source_info' ORDER BY table_name,ordinal_position""",
        (settings['CE_SOURCE_DB_NAME'],))
    source=[{'table':table,'column':column,'type':datatype,'comment':comment}
            for table,column,datatype,comment in cursor.fetchall()]
    db.rollback()
print(json.dumps({'possible_identity_columns':columns,'source_key_and_time_columns':source},ensure_ascii=False,indent=2))
