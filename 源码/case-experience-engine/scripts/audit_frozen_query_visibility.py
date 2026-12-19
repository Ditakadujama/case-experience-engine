"""Check whether frozen query evidence is visible in normal API context."""
import asyncio
from collections import Counter
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote

import httpx
import pymysql

root = Path('/data/.ce-remediation-20261111')
sys.path.insert(0, '/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from clinical_matcher.config import Settings

settings = Settings.load(Path('/data/clinical-trajectory-matcher'))
cohort = json.loads((root / 'frozen-recall-ablation/cohort.private.json').read_text())
keys=sorted({query['query_case'] for query in cohort['queries']})
with pymysql.connect(host=settings.state_db_host,port=settings.state_db_port,
        user=settings.state_db_user,password=settings.state_db_password,
        database=settings.state_db_name,connect_timeout=8,read_timeout=30,
        cursorclass=pymysql.cursors.DictCursor) as db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION READ ONLY')
    cursor.execute('SELECT DISTINCT r.case_key,COALESCE(p.patient_id,r.patient_key) patient_id '
        'FROM records r LEFT JOIN patient_labels p ON p.patient_key=r.patient_key '
        'WHERE r.case_key IN ('+','.join(['%s']*len(keys))+')',keys)
    cases={row['case_key']:row for row in cursor}
    db.rollback()


async def main():
    rows = []
    async with httpx.AsyncClient(trust_env=False, timeout=20) as client:
        for item in cohort['queries']:
            sample = item['sample']
            saved = root / 'frozen-cohort-replay' / (sample + '.request.private.json')
            if saved.exists():
                request = json.loads(saved.read_text())
                basis = 'saved_request'
            else:
                patient = cases[item['query_case']]['patient_id']
                response = await client.get('http://127.0.0.1:8776/case-experience/v1/context/' + quote(patient, safe=''),
                    params={'anchor_time': item['anchor_date'] + 'T00:00:00+08:00'})
                if response.is_error:
                    body = response.json()
                    detail = body.get('detail')
                    errors = ([{'loc': error.get('loc'), 'type': error.get('type'), 'msg': error.get('msg')}
                        for error in detail] if isinstance(detail, list) else detail)
                    rows.append({'sample': sample, 'context_http': response.status_code,
                        'context_error': errors, 'basis': 'read_only_context_recheck'})
                    continue
                request = response.json()
                basis = 'read_only_context_recheck'
            context = request['current_patient_key_context']
            visible = '\n'.join([context.get('patient_summary', ''), context.get('recent_course', ''),
                *context.get('current_key_issues', []), *context.get('current_treatments', []),
                *context.get('organ_support', [])])
            focused = [fact for fact in item['facts'] if fact['concept'] in item['focus']]
            quotes = [fact['evidence']['quote'] for fact in focused]
            rows.append({'sample': sample, 'basis': basis, 'context_http': 200,
                'frozen_focus_facts': len(quotes),
                'exact_focus_quotes_visible': sum(text in visible for text in quotes),
                'normalized_focus_quotes_visible': sum(re.sub(r'\s', '', text) in re.sub(r'\s', '', visible) for text in quotes),
                'focus_terms_visible': sum(text in visible for text in item['focus'])})
    print(json.dumps({'queries': len(rows), 'context_statuses': dict(Counter(row['context_http'] for row in rows)),
        'readable_queries_without_visible_focus_quote': sum(row.get('context_http') == 200
            and row.get('normalized_focus_quotes_visible') == 0 for row in rows),
        'rows': rows}, ensure_ascii=False, indent=2))


asyncio.run(main())
