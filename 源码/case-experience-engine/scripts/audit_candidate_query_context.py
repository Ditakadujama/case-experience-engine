"""Read-only source, event-date and context coverage on the fixed fifty queries."""
import asyncio
from collections import Counter
import json
from pathlib import Path
import re
import sys
import pymysql

sys.path.insert(0, '/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from clinical_matcher.config import Settings as MatcherSettings
matcher_settings=MatcherSettings.load(Path('/data/clinical-trajectory-matcher'))
cohort=json.loads(Path('/data/.ce-remediation-20261111/frozen-recall-ablation/cohort.private.json').read_text())
keys=sorted({query['query_case'] for query in cohort['queries']})
with pymysql.connect(host=matcher_settings.state_db_host,port=matcher_settings.state_db_port,
        user=matcher_settings.state_db_user,password=matcher_settings.state_db_password,
        database=matcher_settings.state_db_name,connect_timeout=8,read_timeout=30,
        cursorclass=pymysql.cursors.DictCursor) as db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION READ ONLY')
    cursor.execute('SELECT DISTINCT r.case_key,COALESCE(p.patient_id,r.patient_key) patient_id '
        'FROM records r LEFT JOIN patient_labels p ON p.patient_key=r.patient_key '
        'WHERE r.case_key IN ('+','.join(['%s']*len(keys))+')',keys)
    cases={row['case_key']:row for row in cursor}
    db.rollback()
sys.path.insert(0,STAGE+'/src')
from case_experience.config import Settings
from case_experience.summary_source import SummarySource
import os
os.chdir('/data/case-experience-engine')
source=SummarySource(Settings.load())


async def main():
    rows=[]
    for query in cohort['queries']:
        case=cases[query['query_case']]
        anchor=query['anchor_date']+'T00:00:00+08:00'
        focused=[fact for fact in query['facts'] if fact['concept'] in query['focus']]
        try:
            timeline=await source.get(case['patient_id'])
            # Use the same source snapshot for the context coverage calculation.
            original_get=source.get
            async def frozen_get(patient):
                return timeline
            source.get=frozen_get
            try:request=await source.context(case['patient_id'],anchor)
            finally:source.get=original_get
            c=request['current_patient_key_context']
            visible='\n'.join([c['patient_summary'],c['recent_course'],*c['current_treatments']])
            refs=[ref for event in timeline.events for ref in event.source_refs]
            raw=timeline.raw_source_snapshot
            row={'sample':query['sample'],'status':'CONTEXT_LOADED',
                'source_references':len(refs),
                'source_references_exact':sum(raw[ref.field][ref.source_start:ref.source_end]==ref.quote for ref in refs),
                'exam_events':sum(event.source_refs[0].field=='transfer_exam_results' for event in timeline.events),
                'focus_facts':len(focused),
                'focus_quotes_visible':sum(re.sub(r'\s','',fact['evidence']['quote']) in re.sub(r'\s','',visible) for fact in focused),
                'focus_quotes_in_dated_past':sum(any(fact['evidence']['quote'] in event.text
                    for event in timeline.events if event.occurred_at.isoformat()<=anchor) for fact in focused),
                'source_version':refs[0].version}
        except Exception as exc:
            row={'sample':query['sample'],'status':'CONTEXT_REJECTED','type':type(exc).__name__}
        rows.append(row)
    print(json.dumps({'candidate':STAGE,'queries':len(rows),'statuses':dict(Counter(row['status'] for row in rows)),
        'readable_queries_without_visible_focus_quote':sum(row.get('focus_quotes_visible')==0 for row in rows),
        'all_collected_references_exact':all(row['source_references']==row['source_references_exact'] for row in rows if row['status']=='CONTEXT_LOADED'),
        'rows':rows},indent=2))


asyncio.run(main())
