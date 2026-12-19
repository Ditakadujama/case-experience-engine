"""Server-only inventory of existing question provenance, without question export.

Read-only clinical DB metadata; operational input traces only. No synthetic
questions are generated and no record is labelled clinician-authored by inference.
"""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

import pymysql
from dotenv import dotenv_values


def main():
    os.chdir('/data/case-experience-engine')
    sys.path.insert(0,'/data/case-experience-engine/src')
    from case_experience.config import Settings
    settings=Settings.load()
    operational=Path(settings.runs_dir)
    entries=[];errors=Counter();prefixes=Counter()
    for folder in sorted(operational.iterdir()):
        if not folder.is_dir():continue
        path=folder/'00_original_question.json'
        if not path.is_file():path=folder/'00_question.json'
        if not path.is_file():continue
        try:
            request=json.loads(path.read_text())
            question=request.get('doctor_question','')
            if not isinstance(question,str) or not question.strip():
                errors['empty_question']+=1;continue
            rid=str(request.get('request_id',''))
            prefix=next((p for p in ('FROZEN','EVAL','CONTROL','SYN','PILOT','RESEARCH','TEST') if rid.upper().startswith(p)),
                        'UNATTRIBUTED')
            prefixes[prefix]+=1
            entries.append({'trace_path':str(folder),'source_file':path.name,
                            'input_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                            'question_sha256':hashlib.sha256(question.strip().encode()).hexdigest(),
                            'request_prefix_class':prefix,
                            'has_patient_id':bool(request.get('query_patient_id')),
                            'has_anchor':bool(request.get('query_anchor_time')),
                            'has_current_context':bool(request.get('current_patient_key_context')),
                            'clinician_authorship_verified':False})
        except (OSError,ValueError,TypeError,AttributeError) as exc:errors[type(exc).__name__]+=1
    config=dotenv_values('/data/case-experience-engine/.env')
    db=pymysql.connect(host=config['CE_SOURCE_DB_HOST'],port=int(config.get('CE_SOURCE_DB_PORT') or 3306),
        user=config['CE_SOURCE_DB_USER'],password=config['CE_SOURCE_DB_PASSWORD'],
        database=config['CE_SOURCE_DB_NAME'],connect_timeout=8,read_timeout=25)
    with db,db.cursor() as cursor:
        cursor.execute('START TRANSACTION READ ONLY')
        cursor.execute('''SELECT table_name,column_name,column_type FROM information_schema.columns
            WHERE table_schema=%s AND column_name REGEXP
            '(^|_)(question|prompt|user_message|query_text|request_text|dialogue|conversation)(_|$)'
            ORDER BY table_name,ordinal_position''',(config['CE_SOURCE_DB_NAME'],))
        columns=[{'table':table,'column':column,'type':kind} for table,column,kind in cursor.fetchall()]
        db.rollback()
    report={'status':'FINISHED','scope':'Configured operational traces and question-like column metadata in configured source schema only',
        'operational_inputs_with_question':len(entries),'unique_question_hashes':len({e['question_sha256'] for e in entries}),
        'inputs_with_patient_anchor_context':sum(e['has_patient_id'] and e['has_anchor'] and e['has_current_context'] for e in entries),
        'request_prefix_counts':dict(prefixes),'read_errors':dict(errors),'question_like_source_columns':columns,
        'clinician_authorship_verified':0,'g6_real_questions_confirmed':0,
        'limitations':['UNATTRIBUTED is not proof of clinician authorship.',
                       'Metadata search cannot rule out questions under other column names, schemas or systems.',
                       'Question count is not a count of clinically distinct, source-verified G6 cases.'],
        'question_text_exported':False,'database_writes':False,'model_calls':False,'knowledge_calls':False}
    out=Path(OUTPUT);out.mkdir(mode=0o700,exist_ok=False)
    for name,value in [('inputs.private.json',entries),('source_columns.private.json',columns),('summary.json',report)]:
        path=out/name;path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n');path.chmod(0o600)
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':main()
