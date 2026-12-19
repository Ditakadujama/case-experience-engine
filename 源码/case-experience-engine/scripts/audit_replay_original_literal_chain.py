"""Audit the literal lineage of actual experience units kept in completed traces."""
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re

from dotenv import dotenv_values
import pymysql

root = Path(REPLAY_ROOT)
settings = dotenv_values('/data/case-experience-engine/.env')
source_fields = ('chief_complaint','instrument_test','checkout','examine','doctor_advice',
                 'inspection_visit','history_illness','surgery_record','monitor','operation_record')
archive_fields = ('daily_overview','orders_execution','rounds_record','progress_record',
                  'abnormal_labs_summary','monitoring_data')
db = pymysql.connect(host=settings['CE_SOURCE_DB_HOST'],
    port=int(settings.get('CE_SOURCE_DB_PORT') or 3306),user=settings['CE_SOURCE_DB_USER'],
    password=settings['CE_SOURCE_DB_PASSWORD'],database='chat_history02',
    connect_timeout=8,read_timeout=40,cursorclass=pymysql.cursors.DictCursor)
counts = Counter()
clause_counts = Counter()
rows = []
archive_cache = {}
parent_cache = {}

def read_json(path):
    return json.loads(path.read_text())

def records(cursor, patient, day):
    key = (patient,day)
    if key not in archive_cache:
        cursor.execute('SELECT id,origin,content_sha256,source_info_ids,'+','.join(archive_fields)+
                       ' FROM icu_daily_archive WHERE patient_id=%s AND archive_date=%s', key)
        archive_cache[key] = cursor.fetchall()
        cursor.execute('SELECT info_id,'+','.join(source_fields)+
                       ' FROM patient_info WHERE patient_id=%s AND date=%s',key)
        parent_cache[key] = cursor.fetchall()
    return archive_cache[key],parent_cache[key]

def literal_chain(cursor, patient, day, claim):
    archives, parents = records(cursor,patient,day)
    exact = []
    for archive in archives:
        pointer_ids = {str(value) for value in json.loads(archive['source_info_ids'] or '[]')}
        archive_match = [field for field in archive_fields if claim in (archive[field] or '')]
        if not archive_match:
            continue
        for parent in parents:
            if str(parent['info_id']) not in pointer_ids:
                continue
            for field in source_fields:
                text = parent[field] or ''
                start = text.find(claim)
                if start >= 0:
                    exact.append({'raw_record_id':parent['info_id'],'raw_field':field,
                        'raw_field_sha256':hashlib.sha256(text.encode()).hexdigest(),
                        'source_start':start,'source_end':start+len(claim),
                        'daily_archive_id':archive['id'],'daily_fields':archive_match,
                        'daily_version':archive['content_sha256']})
    return archives,parents,exact

with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    for trace in sorted((root/'traces').iterdir()):
        if not all((trace/name).is_file() for name in
                   ('answer_response.json','raw_timelines.json','08_case_experience_bundle.json')):
            continue
        counts['completed_traces_reviewed']+=1
        bundle=read_json(trace/'08_case_experience_bundle.json')
        if not isinstance(bundle,dict):
            continue
        timelines={row['case_id']:row for row in read_json(trace/'raw_timelines.json')}
        for unit in bundle.get('case_evidence_units',[]):
            counts['units']+=1
            claim=unit['text']
            timeline=timelines.get(unit['case_id'],{})
            events_by_id={event['event_id']:event for event in timeline.get('events',[])}
            summary=timeline.get('raw_source_snapshot',{})
            summary_sha=hashlib.sha256(json.dumps(summary,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
            status='UNVERIFIED'
            matched=[]
            literal_summary=False
            source_reference_bound=False
            bound_days=set()
            clauses=list(dict.fromkeys(part.strip() for part in re.split(r'[。；\n]+',claim)
                                      if part.strip()))
            clause_bindings={part:[] for part in clauses}
            for event in unit.get('events',[]):
                if event['relative_hours']<=0:
                    continue
                bound=events_by_id.get(event['event_id'])
                if not bound or event['occurred_at']!=bound['occurred_at'] or event['source_refs']!=bound['source_refs']:
                    counts['event_binding_rejected']+=1
                    continue
                for source in event['source_refs']:
                    original=summary.get(source['field']) or ''
                    start,end=source.get('source_start'),source.get('source_end')
                    if (start is None or end is None or source['version']!=summary_sha or
                            str(summary.get('id'))!=source['record_id'] or original[start:end]!=source['quote']):
                        counts['source_reference_rejected']+=1
                        continue
                    source_reference_bound=True
                    literal_summary=literal_summary or claim in source['quote']
                    if len(claim.strip())<16:
                        continue
                    day=datetime.fromisoformat(event['occurred_at']).date()
                    if day in bound_days:
                        continue
                    bound_days.add(day)
                    archives,parents,exact=literal_chain(cursor,timeline['patient_id'],day,claim)
                    counts['literal_summary_event_days_checked']+=1
                    counts['event_days_with_daily_archive']+=bool(archives)
                    counts['event_days_with_original_rows']+=bool(parents)
                    matched.extend(exact)
                    for part in clauses:
                        if len(part)>=16:
                            _,_,bindings=literal_chain(cursor,timeline['patient_id'],day,part)
                            clause_bindings[part].extend(bindings)
            if matched:
                status='LITERAL_DAILY_AND_ORIGINAL_CHAIN'
            elif literal_summary:
                status='SUMMARY_LITERAL_ORIGINAL_UNVERIFIED'
            elif source_reference_bound:
                status='SUMMARY_REFERENCE_BOUND_CLAIM_PARAPHRASED_ORIGINAL_UNVERIFIED'
            counts[status]+=1
            verified=sum(bool(bindings) for bindings in clause_bindings.values())
            clause_counts['total_clauses']+=len(clauses)
            clause_counts['below_minimum_characters']+=sum(len(part)<16 for part in clauses)
            clause_counts['clauses_with_literal_daily_and_original_chain']+=verified
            clause_counts['units_with_any_literal_clause_chain']+=bool(verified)
            clause_counts['units_with_every_clause_bound']+=bool(clauses) and verified==len(clauses)
            rows.append({'trace_id':trace.name,'unit_id':unit['id'],'claim_sha256':hashlib.sha256(claim.encode()).hexdigest(),
                'status':status,'exact_original_bindings':matched,
                'clauses':[{'sha256':hashlib.sha256(part.encode()).hexdigest(),'characters':len(part),
                    'exact_original_bindings':bindings} for part,bindings in clause_bindings.items()]})
    db.rollback()
result={'counts':dict(counts),'clause_counts':dict(clause_counts),'minimum_claim_chars':16,
        'scope':'literal experience-quote audit only; no clinical adjudication or first-availability proof'}
os.umask(0o077)
with (root/'original_literal_clause_chain.private.json').open('x') as stream:
    json.dump({**result,'rows':rows},stream,indent=2)
print(json.dumps(result,indent=2))
