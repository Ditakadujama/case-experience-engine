"""Check live source migration versions and extraction coverage, read only."""
import json
from pathlib import Path
import sys

import pymysql

root=Path('/data/clinical-trajectory-matcher')
sys.path.insert(0,str(root/'src'))
from clinical_matcher.config import Settings
from clinical_matcher.summary import PARSER_VERSION

s=Settings.load(root)
with pymysql.connect(host=s.state_db_host,port=s.state_db_port,user=s.state_db_user,
    password=s.state_db_password,database=s.state_db_name,connect_timeout=8,read_timeout=30) as db, db.cursor() as q:
    q.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
    q.execute("""SELECT COALESCE(JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.metadata.parser_version')),'missing'),
        COALESCE(JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.status')),'pending'),COUNT(*)
        FROM records r LEFT JOIN extracts e ON e.record_key=r.record_key
            AND e.content_hash=r.content_hash AND e.configuration=%s
        WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source'))=%s GROUP BY 1,2""",
        (s.fingerprint(),s.active_sources()[0]))
    counts=[{'parser_version':version,'extraction_status':status,'days':count}
            for version,status,count in q.fetchall()]
    db.rollback()
print(json.dumps({'runtime_parser_version':PARSER_VERSION,'current_source_days':counts},indent=2))
