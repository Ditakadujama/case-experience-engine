"""Freeze real logged question candidates privately; not a G6 pass or gold set."""
from collections import Counter
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re

import pymysql
from dotenv import dotenv_values


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()


PREDICTION_MARKERS = {
    'forecast_verb': re.compile(r'预测|预判|预估|forecast|predict', re.I),
    'future_question': re.compile(r'(?:未来|接下来|下一步|后续|今后).{0,35}(?:会不会|是否会|会如何|可能发生|演变|走向|趋势|病情变化)'),
    'possible_outcome': re.compile(r'(?:是否会|会不会|多久能|何时能).{0,24}(?:出现|发生|恶化|好转|恢复|脱机|拔管|转出|复发)'),
}


def main():
    os.umask(0o077)
    config=dotenv_values('/data/case-experience-engine/.env')
    root=Path(OUTPUT);root.mkdir(mode=0o700,exist_ok=False)
    db=pymysql.connect(host=config['CE_SOURCE_DB_HOST'],port=int(config.get('CE_SOURCE_DB_PORT') or 3306),
        user=config['CE_SOURCE_DB_USER'],password=config['CE_SOURCE_DB_PASSWORD'],
        database=config['CE_SOURCE_DB_NAME'],connect_timeout=8,read_timeout=40,
        cursorclass=pymysql.cursors.DictCursor)
    with db,db.cursor() as cursor:
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        cursor.execute('''SELECT id,patient_id,create_time,question FROM chat_history c
            WHERE question IS NOT NULL AND CHAR_LENGTH(TRIM(question)) BETWEEN 3 AND 3000
              AND patient_id IS NOT NULL AND CHAR_LENGTH(TRIM(patient_id))>0
              AND create_time IS NOT NULL
              AND EXISTS (SELECT 1 FROM icu_disease_summary s WHERE s.patient_id=c.patient_id)
            ORDER BY id''')
        rows=cursor.fetchall();db.rollback()
    # Sampling is fixed before any clinical classification or answer generation.
    prediction_only=globals().get('PREDICTION_ONLY',False)
    seed='logged-prediction-seed-20261113:' if prediction_only else 'logged-question-seed-20261112:'
    rows.sort(key=lambda row:hashlib.sha256((seed+str(row['id'])).encode()).hexdigest())
    selected=[];seen=set()
    if prediction_only:
        baseline=root.parent/'logged-question-candidates-v1'
        original=baseline/'questions.private.json'
        assert hashlib.sha256(original.read_bytes()).hexdigest()==json.loads((baseline/'summary.json').read_text())['private_corpus_sha256']
        seen.update(e['question_sha256'] for e in json.loads(original.read_text()))
    matching=Counter()
    for row in rows:
        if prediction_only:
            markers=[key for key,pattern in PREDICTION_MARKERS.items() if pattern.search(row['question'])]
            if not markers:continue
        key=hashlib.sha256(row['question'].strip().encode()).hexdigest()
        if key in seen:continue
        seen.add(key)
        if prediction_only:matching.update(markers)
        limit=40 if prediction_only else 300
        if len(selected)>=limit:
            if prediction_only:continue
            break
        prefix='LP' if prediction_only else 'LQ'
        selected.append({'sample':f'{prefix}{len(selected)+1:03d}','source_row':row,
            'source_row_sha256':digest(row),'question_sha256':key,
            'source':'chat_history','clinician_authorship':'UNVERIFIED',
            'clinical_suitability':'NOT_REVIEWED','encounter_identity':'UNVERIFIED',
            'historical_input_availability':'UNKNOWN','record_time_timezone':'NOT_VERIFIED',
            'strict_historical_evaluation_eligible':False})
    private=root/'questions.private.json'
    private.write_text(json.dumps(selected,ensure_ascii=False,indent=2,default=str)+'\n');private.chmod(0o600)
    restored=json.loads(private.read_text())
    assert len(restored)==len(selected)
    assert all(digest(entry['source_row'])==entry['source_row_sha256'] for entry in restored)
    flags=Counter()
    for entry in selected:
        text=entry['source_row']['question']
        if re.search(r'总结|摘要|小结|汇总',text):flags['summary_word_present']+=1
        if re.search(r'测试|合成|synthetic|test\b',text,re.I):flags['test_word_present']+=1
    report={'status':'FROZEN','timestamp':datetime.now(timezone.utc).isoformat(),
        'source_rows_with_question_patient_time_and_matching_summary':len(rows),
        'selected_distinct_questions':len(selected),'distinct_patients':len({e['source_row']['patient_id'] for e in selected}),
        'selection':'lowest SHA256(seed:id), deduplicate stripped question text; no success-based selection',
        'private_corpus_sha256':hashlib.sha256(private.read_bytes()).hexdigest(),
        'source_row_roundtrip_hashes_verified':True,'lexical_flags_not_classification':dict(flags),
        'clinically_reviewed_questions':0,'clinician_authorship_verified':0,'g6_questions_completed':0,
        'clinical_answers_generated':0,'clinical_validation':False,'database_writes':False,
        'model_calls':False,'knowledge_calls':False,'patient_or_question_text_exported':False,
        'limitations':['Logged requests may include automatic prompts and tests.',
                      'Clinical suitability, patient state at the question time and question timestamp timezone remain unverified.',
                      'A matching patient identifier does not prove an encounter or ICU stay mapping.',
                      'This corpus is a private candidate pool, not 300 completed or clinician-validated G6 cases.']}
    if prediction_only:
        report.update(selection='future-intent lexical screen, fixed hash order, up to 40 new distinct questions',
                      prediction_marker_counts_all_distinct_excluding_original=dict(matching),
                      excludes_original_question_corpus=True,prediction_classification_verified=False)
        report['limitations'][-1]='Future-intent words identify candidates and require task classification.'
    path=root/'summary.json';path.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n');path.chmod(0o600)
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':main()
