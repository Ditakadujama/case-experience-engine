"""Read-only source snapshots and fixed holdout/expansion inventory, no model calls."""
import hashlib
import json
import os
import random
import re
import sys
from datetime import timedelta
from pathlib import Path

import pymysql
import prepare_patient20 as prep
import run_patient20_pilot as pilot
from case_experience.config import Settings
from case_experience.summary_source import SummarySource

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'data/experiments/eligible20_20261011'
MATCHER=ROOT.parent/'clinical-trajectory-matcher'
sys.path.insert(0,str(MATCHER/'src'))
from clinical_matcher.config import Settings as MatcherSettings

def prepare():
    os.umask(0o077)
    if (OUT/'selection_plan.private.json').exists():
        raise ValueError('INVENTORY_ALREADY_FROZEN')
    ms=MatcherSettings.load(MATCHER)
    connection=pymysql.connect(host=ms.state_db_host,port=ms.state_db_port,user=ms.state_db_user,
        password=ms.state_db_password,charset='utf8mb4',cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=8,read_timeout=45)
    try:
        with connection.cursor() as q:
            q.execute('START TRANSACTION READ ONLY')
            q.execute('SELECT patient_id,COUNT(*) n,MIN(visit_date) first_day,MAX(visit_date) last_day '
                'FROM medical_records.medical_records GROUP BY patient_id '
                'HAVING DATEDIFF(MAX(visit_date),MIN(visit_date))>=5 AND COUNT(*)>=6 ORDER BY patient_id')
            catalog=q.fetchall()
            q.execute('SELECT DISTINCT patient_id,visit_date FROM medical_records.medical_records')
            days={}
            for row in q.fetchall():days.setdefault(row['patient_id'],set()).add(row['visit_date'])
            before=pilot.read(OUT/'matcher_before.private.json')
            indexed={c['patient_id'] for c in before['cases'] if c['ready']+c['partial']>0}
            old=pilot.read(ROOT/'data/experiments/patient20_20261009/source_map.private.json')
            old_ids={r['query_patient_id'] for r in old}
            dev={r['query_patient_id'] for r in old if r['study_id'] in ('P01','P02')}
            candidates=[r for r in catalog if r['patient_id'] not in indexed|dev and
                r['first_day']+timedelta(days=5) in days[r['patient_id']]]
            random.Random(20261011).shuffle(candidates)
            priority={r['query_patient_id']:int(r['study_id'][1:]) for r in old if r['query_patient_id'] not in dev}
            candidates.sort(key=lambda r:(0,priority[r['patient_id']]) if r['patient_id'] in priority else (1,0))
            pids=[r['patient_id'] for r in candidates]
            rows=[]
            for start in range(0,len(pids),100):
                selected=pids[start:start+100]
                q.execute('SELECT * FROM medical_records.medical_records WHERE patient_id IN ('+
                    ','.join(['%s']*len(selected))+') ORDER BY patient_id,visit_date,id',selected)
                rows.extend(q.fetchall())
    finally:connection.rollback();connection.close()
    rows=json.loads(json.dumps(rows,default=str,ensure_ascii=False))
    grouped={}
    titles=set()
    for row in rows:
        grouped.setdefault(str(row['patient_id']),[]).append(row)
        titles.update(m['title'].strip() for m in prep.STANDARD.finditer(row.get('operation_record') or ''))
    heldout=sorted(set(pids)|old_ids)
    entries=[]
    for number,item in enumerate(candidates,1):
        sid=f'S{number:03d}';pid=item['patient_id'];source_rows=grouped[pid]
        source_hash=pilot.digest(source_rows)
        patient=prep.prepare_patient(source_rows,sid,titles,source_hash)
        split=prep.candidate_split(patient)
        entry={'study_id':sid,'patient_id':pid,'source_hash':source_hash,'metadata':item,
            'prepared_status':'READY_FOR_SOURCE_REVIEW','prior_study_id':next((r['study_id'] for r in old if r['query_patient_id']==pid),None)}
        pilot.save(OUT/'source_private'/f'{sid}.json',{'medical_records':source_rows})
        pilot.save(OUT/'prepared'/f'{sid}.json',patient)
        if split is None:entry['prepared_status']='NO_VISIBLE_DOCUMENTS'
        else:
            current,hidden=split
            pilot.save(OUT/'model_inputs'/f'{sid}.json',current)
            pilot.save(OUT/'evaluator_only/records'/f'{sid}.json',hidden)
            try:
                context,selection=pilot.select_context(current)
                target=(__import__('datetime').datetime.fromisoformat(current['anchor_time'])+timedelta(days=3)).date().isoformat()
                if not any(d['document_time'][:10]==target and d['availability_proxy'][:10]==target for d in hidden['window_documents']):
                    raise ValueError('NO_TARGET_DAY_DOCUMENT')
                entry.update(current_hash=pilot.digest(current),context=context,selection=selection,
                    anchor_time=current['anchor_time'],target_date=target)
            except ValueError as exc:entry['prepared_status']=str(exc)
        entries.append(json.loads(json.dumps(entry,default=str)))
    source=SummarySource(Settings.load());snapshots={str(r['patient_id']):r for r in source.snapshot_rows()}
    expansion=[]
    for case in before['cases']:
        if case['patient_id'] in heldout or case['ready']+case['partial'] or not 6<=case['records']<=30:continue
        text=snapshots[case['patient_id']]['post_transfer_condition'] or ''
        coverage=[bool(re.search(p,text,re.I)) for p in ('呼吸机|机械通气|有创|HFNC|高流量',
            '去甲|血管活性|升压','感染|肺炎|脓毒','体温|发热|Tmax')]
        if sum(coverage)<2:continue
        expansion.append({**case,'clinical_topic_coverage':coverage,
            'source_text_hash':hashlib.sha256(text.encode()).hexdigest()})
    random.Random(20261011).shuffle(expansion)
    expansion.sort(key=lambda c:(-sum(c['clinical_topic_coverage']),c['records']))
    if len(expansion)<450:raise ValueError('INSUFFICIENT_EXPANSION_RESERVES')
    pilot.save(OUT/'selection_plan.private.json',{'seed':20261011,'raw_source':'medical_records.medical_records',
        'metadata_catalog_count':len(catalog),'candidates':entries,'excluded_patient_ids':heldout,
        'before_fact_cases':585,'first_target_fact_cases':800,'optional_target_fact_cases':1000,
        'expansion_candidates':expansion,'source_settings_fingerprint':ms.fingerprint(),
        'preparation_version':prep.VERSION,'selection_basis':'fixed metadata order; original non-development cases first, then seeded random; no forecasts or outcome values used'})
    print(json.dumps({'prepared_candidates':len(entries),'prepared_ready':sum(e['prepared_status']=='READY_FOR_SOURCE_REVIEW' for e in entries),
        'heldout':len(heldout),'expansion_reserves':len(expansion),'first_215_records':sum(c['records'] for c in expansion[:215])}),flush=True)

if __name__=='__main__':prepare()
