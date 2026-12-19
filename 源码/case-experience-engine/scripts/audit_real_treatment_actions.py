"""Check explicit treatment action clauses in real summaries without exporting text."""
from collections import Counter
import json
from pathlib import Path
import re
import sys

from dotenv import dotenv_values
import pymysql

live=Path('/data/case-experience-engine')
sys.path.insert(0,'/data/.ce-remediation-20261110/candidate-834d20ff478b/src')
from case_experience.summary_source import FIELDS, parse_summary
from case_experience.temporal import BoundaryError
from case_experience.treatment_status import MARKERS, UNCERTAIN

config=dotenv_values(live/'.env')
db=pymysql.connect(host=config['CE_SOURCE_DB_HOST'],port=int(config.get('CE_SOURCE_DB_PORT') or 3306),
    user=config['CE_SOURCE_DB_USER'],password=config['CE_SOURCE_DB_PASSWORD'],
    database=config['CE_SOURCE_DB_NAME'],charset='utf8mb4',connect_timeout=8,read_timeout=35,
    cursorclass=pymysql.cursors.DictCursor)
rules=[
    ('NOT_PERFORMED',r'^(?:尚未|未予|未给予|未行|未使用|未实施|未接受|未启动)'),
    ('CANCELLED',r'^(?:取消|撤销)'),
    ('PLANNED',r'^(?:拟|计划|建议|暂缓)'),
    ('STOPPED',r'^(?:停止|停用|撤除|撤离)'),
    ('CONTINUED',r'^(?:继续|持续使用|维持)'),
    ('EXECUTED',r'^(?:已予|已行|已使用|已启动|已实施|给予|启动)'),
]
rules=[(name,re.compile(pattern)) for name,pattern in rules]
target=re.compile(r'抗感染|CRRT|ECMO|机械通气|血管活性药|升压药|气管插管|血液透析|手术',re.I)
complex_clause=re.compile(r'或|若|考虑|必要时|可能|不能|并非|不详|然后|随后|后续|后改|仍未|以及|改用')
targeted=globals().get('TARGETED_NONEXECUTION',False)
execution_only=globals().get('TARGETED_EXECUTION',False)
if targeted:
    rules=[(name,pattern) for name,pattern in rules if name in ('NOT_PERFORMED','CANCELLED','PLANNED')]
if execution_only:
    rules=[(name,pattern) for name,pattern in rules if name=='EXECUTED']
counts=Counter()
failures=Counter()
status_differences=Counter()
seen=set()
examined=0
with db,db.cursor() as cursor:
    cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    filter_sql = ' AND post_transfer_condition REGEXP %s' if targeted or execution_only else ''
    args = (r'(尚未|未予|未给予|未行|未使用|未实施|未接受|未启动|取消|撤销|拟|计划|建议|暂缓).{0,12}(抗感染|CRRT|ECMO|机械通气|血管活性药|升压药|气管插管|血液透析|手术)',) if targeted else ()
    if execution_only:
        args=(r'(已予|已行|已使用|已启动|已实施|给予|启动).{0,12}(抗感染|CRRT|ECMO|机械通气|血管活性药|升压药|气管插管|血液透析|手术)',)
    cursor.execute('SELECT '+FIELDS+' FROM icu_disease_summary WHERE summary_through_date IS NOT NULL '
        +filter_sql+" ORDER BY SHA2(CONCAT('treatment-audit-20261110:',id),256) LIMIT "+('1500' if targeted or execution_only else '500'),args)
    for row in cursor.fetchall():
        examined+=1
        try:
            timeline=parse_summary(row)
        except (ValueError,BoundaryError):
            continue
        # Reconstruct expected candidates from the dated, verbatim observation
        # quotes. The action events themselves do not define the expected labels.
        actual={(e.occurred_at,e.text):(e.action_status,e.kind,bool(e.treatment_ref))
                for e in timeline.events if re.search(r'_TX\d+$',e.event_id)}
        for observation in timeline.events:
            if re.search(r'_TX\d+$',observation.event_id):
                continue
            for text in re.split(r'[。；，,\n]',observation.text):
                cleaned=text.strip()
                if not target.search(cleaned) or complex_clause.search(cleaned):
                    continue
                for expected,pattern in rules:
                    match=pattern.search(cleaned)
                    if not match or not target.search(cleaned[match.end():]):
                        continue
                    key=(str(row['id']),observation.occurred_at,text)
                    if key in seen:
                        break
                    seen.add(key)
                    counts[expected]+=1
                    recorded=actual.get((observation.occurred_at,text))
                    executed=expected in ('EXECUTED','CONTINUED','STOPPED')
                    if recorded is None:
                        failures['no_action_event']+=1
                    elif recorded[2] and not executed:
                        failures['nonexecution_exposed_as_treatment_ref']+=1
                    elif recorded[0]!=expected:
                        failures[expected+'_status_difference']+=1
                        labels=','.join(marker.lastgroup for marker in MARKERS.finditer(text))
                        status_differences[f'{expected}->{recorded[0]}:{labels}:uncertain={bool(UNCERTAIN.search(text))}']+=1
                    elif recorded[1]!=('treatment' if executed else 'observation') or recorded[2]!=executed:
                        failures['wrong_kind_or_reference']+=1
                    break
        if (all(counts[status]>=20 for status,_ in rules) if targeted else sum(counts.values())>=100):
            break
    db.rollback()
print(json.dumps({'summaries_examined':examined,'action_clauses':sum(counts.values()),
    'expected_statuses':dict(counts),'differences':dict(failures),
    'status_differences':dict(status_differences),
    'scope':'literal_markers_in_dated_summary_quotes'},indent=2))
