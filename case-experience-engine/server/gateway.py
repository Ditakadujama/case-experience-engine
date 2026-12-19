"""Read-only SSH stdio gateway, installed separately from the recall service."""
import base64
import json
import os
import sys
from pathlib import Path
import httpx
import pymysql
from dotenv import dotenv_values

values={**dotenv_values(os.getenv('CE_SOURCE_ENV','/data/case-processing/.env')),**os.environ}

def connect():
    return pymysql.connect(host=values.get('DB_HOST','localhost'),port=int(values.get('DB_PORT',3306)),
        user=values.get('DB_USER','root'),password=values.get('DB_PASSWORD',''),database=values.get('DB_NAME','medical_records'),
        charset='utf8mb4',cursorclass=pymysql.cursors.DictCursor,connect_timeout=10,read_timeout=30,autocommit=False)

def run(request):
    op=request['op'];params=request.get('params',{})
    if op in ('health','openapi','recall'):
        path={'health':'/health','openapi':'/openapi.json','recall':'/api/v1/similar-cases/search'}[op]
        with httpx.Client(trust_env=False,timeout=180) as client:
            r=client.post('http://127.0.0.1:9001'+path,json=params) if op=='recall' else client.get('http://127.0.0.1:9001'+path)
            r.raise_for_status();return r.json()
    c=connect()
    try:
        with c.cursor() as q:
            q.execute('START TRANSACTION READ ONLY')
            if op=='catalog':
                q.execute('SELECT patient_id,COUNT(*) records,MIN(visit_date) first_date,MAX(visit_date) last_date FROM medical_records GROUP BY patient_id HAVING COUNT(*)>=2 ORDER BY patient_id LIMIT %s',(min(int(params.get('limit',30)),100),))
                return [{**r,'case_key':str(r['patient_id'])} for r in q.fetchall()]
            if op=='raw':
                q.execute('SELECT id,patient_id,visit_date,operation_record FROM medical_records WHERE patient_id=%s ORDER BY visit_date,id LIMIT 501',(params['patient_id'],))
                rows=q.fetchall()
                if len(rows)>500:raise ValueError('TOO_MANY_RAW_DAYS')
                return rows
            raise ValueError('UNKNOWN_OPERATION')
    finally:c.rollback();c.close()

if __name__=='__main__':
    print('CE_RPC_READY',flush=True)
    for line in sys.stdin:
        try:
            request=json.loads(base64.b64decode(line.strip()))
            response={'ok':True,'data':run(request)}
        except Exception as exc:
            response={'ok':False,'error_type':type(exc).__name__}
        encoded=base64.b64encode(json.dumps(response,ensure_ascii=False,default=str).encode()).decode()
        print('CE_RPC_RESULT '+encoded,flush=True)
