"""Read-only compact-index benchmark; no full-source baseline is loaded."""
from collections import Counter
import json
from pathlib import Path
import resource
import sys
from time import perf_counter

available=int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
    if line.startswith('MemAvailable:')))
if available<800*1024:
    print(json.dumps({'status':'MEMORY_HEADROOM_INSUFFICIENT','available_kib':available}))
    raise SystemExit(0)
sys.path.insert(0,STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.engine import Engine

settings=Settings.load(Path('/data/clinical-trajectory-matcher'))
store=Store(settings)
started=perf_counter()
cases=Engine(settings,store).load_recall_cases()
elapsed=perf_counter()-started
statuses=Counter(row['status'] for case in cases.values() for row in case['records'])
counts={'cases':len(cases),'records':sum(len(case['records']) for case in cases.values()),
    'facts':sum(len(case['facts']) for case in cases.values()),
    'cases_with_facts':sum(bool(case['facts']) for case in cases.values())}
slots=','.join(['%s']*len(settings.active_sources()))
with store.connection() as connection:
    connection.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    expected=connection.execute('''SELECT COUNT(DISTINCT r.case_key) cases,COUNT(*) records,
        COALESCE(SUM(JSON_LENGTH(e.payload,'$.facts')),0) facts
        FROM records r LEFT JOIN extracts e ON e.record_key=r.record_key AND e.content_hash=r.content_hash
        AND e.configuration=%s WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) IN ('''+slots+')',
        [settings.fingerprint(),*settings.active_sources()]).fetchone()
print(json.dumps({'status':'OK','candidate':STAGE,'counts':counts,'record_statuses':dict(statuses),
    'sql_counts_match':all(counts[name]==int(expected[name]) for name in ('cases','records','facts')),
    'elapsed_seconds':round(elapsed,3),'process_peak_rss_kib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
    'contains_full_source_rows':any('rows' in case for case in cases.values()),
    'clinical_thresholds_changed':False,'legacy_full_source_reader_not_executed':True},indent=2))
