"""Replay future selection on actual dated summaries; report aggregate coverage."""
from collections import Counter
from datetime import timedelta
import json
from pathlib import Path
import sys

from dotenv import dotenv_values
import pymysql

root=Path('/data/case-experience-engine')
sys.path.insert(0,'/data/.ce-remediation-20261110/candidate-834d20ff478b/src')
from case_experience.config import Settings
from case_experience.engine import followup_events, bounded_events
from case_experience.event_selection import is_critical, select_events
from case_experience.summary_source import FIELDS, parse_summary
from case_experience.temporal import split, BoundaryError

config=dotenv_values(root/'.env')
max_input=int(config.get('CE_MAX_INPUT_CHARS') or Settings.model_fields['max_input_chars'].default)
db=pymysql.connect(host=config['CE_SOURCE_DB_HOST'],port=int(config.get('CE_SOURCE_DB_PORT') or 3306),
    user=config['CE_SOURCE_DB_USER'],password=config['CE_SOURCE_DB_PASSWORD'],
    database=config['CE_SOURCE_DB_NAME'],charset='utf8mb4',connect_timeout=8,read_timeout=35,
    cursorclass=pymysql.cursors.DictCursor)
goals={'DIAGNOSTIC_CLUE','TRAJECTORY','RISK_SIGNAL','TREATMENT_PATH','RESPONSE_PATTERN','OUTCOME_REFERENCE'}
longest=globals().get('LONGEST_SUMMARIES',False)
sample_size=30 if longest else 100
budget=globals().get('EVENT_CHAR_BUDGET',20000)
counts={label:Counter() for label in ('72_hours','unbounded')}
seen=set()
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    cursor.execute('SELECT '+FIELDS+' FROM icu_disease_summary WHERE summary_through_date IS NOT NULL '
        +("ORDER BY CHAR_LENGTH(post_transfer_condition) DESC,id LIMIT 100" if longest
          else "ORDER BY SHA2(CONCAT('future-audit-20261110:',id),256) LIMIT 500"))
    for row in cursor.fetchall():
        patient=str(row['patient_id'])
        if patient in seen:
            continue
        try:
            timeline=parse_summary(row)
            anchor=min(event.occurred_at for event in timeline.events)
            past,future=split(timeline,anchor,allow_retrospective=True)
        except (ValueError,BoundaryError):
            continue
        if not future:
            continue
        seen.add(patient)
        for label,horizons in (('72_hours',[72]),('unbounded',[])):
            c=counts[label]
            scoped=followup_events(future,anchor,goals,horizons)
            critical={event.event_id for event in scoped if is_critical(event)}
            # Reproduce the previous available-date/type dedup and six-event cap.
            legacy=[]
            legacy_keys=set()
            for event in scoped:
                key=(event.available_at.date(),event.kind)
                if key in legacy_keys:
                    continue
                legacy.append(event)
                legacy_keys.add(key)
                if len(legacy)==6:
                    break
            selected=select_events(scoped,anchor,max_chars=budget)
            coverage=selected['coverage']
            decisions=selected['decisions']
            ids={event.event_id for event in scoped}
            returned={event['event_id'] for event in selected['events']}
            omitted={row['event_id'] for row in decisions if not row['selected']}
            assert len(decisions)==len(ids)==len(scoped) and returned|omitted==ids and not (returned&omitted)
            assert set(coverage['omitted_critical_event_ids'])==critical-returned
            assert bool(coverage['warning'])==bool(critical-returned)
            assert all(event['relative_hours']>0 for event in selected['events'])
            original={event.event_id:event for event in scoped}
            for event in selected['events']:
                source=original[event['event_id']]
                assert event['text']==source.text
                assert [ref['quote'] for ref in event['source_refs']]==[ref.quote for ref in source.source_refs]
            c['available_events']+=len(scoped)
            c['critical_keyword_events']+=len(critical)
            c['legacy_selected']+=len(legacy)
            c['legacy_critical_selected']+=sum(is_critical(event) for event in legacy)
            c['legacy_critical_quote_truncated']+=sum(is_critical(event) and any(len(ref.quote)>200 for ref in event.source_refs) for event in legacy)
            c['current_selected']+=len(returned)
            c['current_critical_selected']+=len(critical & returned)
            c['current_critical_omitted']+=len(critical-returned)
            c['current_cases_with_critical_warning']+=bool(critical-returned)
            # Exceeding this lower bound proves the full model input cannot fit.
            minimal={'cases':[{'past_state':bounded_events(past,anchor,past=True),
                               'future_events':selected['events'],'future_coverage':coverage}]}
            size=len(json.dumps(minimal,ensure_ascii=False,default=str))
            c['largest_minimal_model_input_chars']=max(c['largest_minimal_model_input_chars'],size)
            c['minimal_input_exceeds_live_limit']+=size>max_input
        if len(seen)==sample_size:
            break
    db.rollback()
print(json.dumps({'patient_summaries':len(seen),'anchor_rule':'first_dated_event_stress_replay',
    'keyword_scope':'critical mentions including negation, not confirmed outcomes',
    'sample':'longest_summaries' if longest else 'seeded',
    'event_text_budget_chars':budget,'configured_input_limit_chars':max_input,'coverage':{k:dict(v) for k,v in counts.items()}},indent=2))
