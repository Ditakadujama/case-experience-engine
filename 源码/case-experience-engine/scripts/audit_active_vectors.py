"""Run on the matcher host with direct_server_check.py. Output aggregate counts only."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from pathlib import Path
import sys
from urllib.parse import quote
from urllib.request import build_opener, ProxyHandler, Request
from uuid import uuid5, NAMESPACE_URL

import pymysql

sys.path.insert(0, '/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from clinical_matcher.config import Settings
from clinical_matcher.models import ExtractedRecord
from clinical_matcher.retrieval import documents


def stored_points(settings, configuration):
    fields = ['case_id', 'fact_id']
    condition = {'must': [{'key': 'configuration', 'match': {'value': configuration}}]}
    if settings.qdrant_url:
        opener = build_opener(ProxyHandler({}))
        url = settings.qdrant_url.rstrip('/') + '/collections/' + quote(settings.qdrant_collection, safe='') + '/points/scroll'
        request = {'limit': 1000, 'with_payload': fields, 'with_vector': False, 'filter': condition}
        while True:
            req = Request(url, json.dumps(request).encode(), {'Content-Type': 'application/json'})
            with opener.open(req, timeout=25) as response:
                result = json.load(response)['result']
            for point in result['points']:
                yield str(point['id']), point.get('payload') or {}
            if result['next_page_offset'] is None:
                return
            request['offset'] = result['next_page_offset']

    from qdrant_client import QdrantClient, models
    from contextlib import closing

    # SQLite backup obtains a consistent read without opening the live Qdrant writer.
    # The private snapshot stays on the server and is removed on exit.
    collection = Path('collection') / settings.qdrant_collection / 'storage.sqlite'
    source = settings.qdrant_path / collection
    with TemporaryDirectory(prefix='vector-audit-', dir='/data/.ce-remediation-20261110') as temp:
        target = Path(temp) / collection
        target.parent.mkdir(parents=True)
        shutil.copyfile(settings.qdrant_path / 'meta.json', Path(temp) / 'meta.json')
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=10)) as src:
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
        with closing(QdrantClient(path=temp)) as client:
            offset = None
            while True:
                points, offset = client.scroll(settings.qdrant_collection, limit=1000,
                    scroll_filter=models.Filter.model_validate(condition),
                    offset=offset, with_vectors=False, with_payload=fields)
                for point in points:
                    yield str(point.id), point.payload or {}
                if offset is None:
                    return


def audit():
    started = datetime.now(timezone.utc).isoformat()
    settings = Settings.load(Path('/data/clinical-trajectory-matcher'))
    sources = settings.active_sources()
    if not sources:
        return {'status': 'ACTIVE_SOURCE_UNAVAILABLE'}
    configuration = settings.fingerprint()
    db = pymysql.connect(host=settings.state_db_host, port=settings.state_db_port,
        user=settings.state_db_user, password=settings.state_db_password,
        database=settings.state_db_name, connect_timeout=8, read_timeout=30)
    counts = Counter()
    cases = set()
    dates = {}
    facts_by_case = defaultdict(list)
    with db, db.cursor(pymysql.cursors.SSCursor) as cursor:
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        slots = ','.join(['%s'] * len(sources))
        cursor.execute(f"""SELECT r.case_key, r.record_key, r.archive_date, e.payload
            FROM records r LEFT JOIN extracts e ON e.record_key=r.record_key
            AND e.content_hash=r.content_hash AND e.configuration=%s
            WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) IN ({slots})
            ORDER BY r.case_key, r.archive_date, r.record_key""", (configuration, *sources))
        for case, record, day, payload in cursor:
            cases.add(case)
            dates[record] = (case, day)
            counts['active_days'] += 1
            if payload is None:
                counts['pending_days'] += 1
                continue
            extraction = ExtractedRecord.model_validate_json(payload)
            counts[extraction.status + '_days'] += 1
            counts['days_with_facts'] += bool(extraction.facts)
            counts['facts'] += len(extraction.facts)
            facts_by_case[case].extend(extraction.facts)
        db.rollback()

    latest = {}
    for case, day in dates.values():
        latest[case] = max(latest.get(case, day), day)
    expected = {}
    for case, facts in facts_by_case.items():
        records_by_fact = {fact.id: fact.record_key for fact in facts}
        for doc in documents(facts):
            point = str(uuid5(NAMESPACE_URL, f"{configuration}:{doc['fact_id']}:{doc['text']}"))
            expected[point] = (case, doc['fact_id'], records_by_fact[doc['fact_id']])

    present = set()
    for identifier, payload in stored_points(settings, configuration):
        counts['stored_points_current_configuration'] += 1
        if identifier not in expected:
            continue
        case, fact_id, _ = expected[identifier]
        if (case, fact_id) == (payload.get('case_id'), payload.get('fact_id')):
            present.add(identifier)
        else:
            counts['point_payload_mismatches'] += 1

    eligible_days = {record for _, _, record in expected.values()}
    indexed_days = {expected[point][2] for point in present}
    indexed_cases = {expected[point][0] for point in present}
    missing_cases = {case for point, (case, _, _) in expected.items() if point not in present}
    checkpoint = Path('/data/.ce-nightly-backfill/progress.private.json')
    if checkpoint.is_file():
        completed = json.loads(checkpoint.read_text()).get('completed', {})
        counts['missing_vector_cases_in_nightly_completed_map'] = len(missing_cases & completed.keys())
    counts['cases_missing_expected_vectors'] = len(missing_cases)
    return {'status': 'OK', 'started_utc': started, 'finished_utc': datetime.now(timezone.utc).isoformat(),
        'counts': dict(counts) | {'active_cases': len(cases), 'expected_points': len(expected),
            'matching_points': len(present), 'missing_or_mismatched_points': len(expected) - len(present),
            'nonmatching_stored_points': counts['stored_points_current_configuration'] - len(present),
            'days_expected_to_have_vectors': len(eligible_days), 'days_with_matching_vector': len(indexed_days),
            'cases_with_matching_vector': len(indexed_cases),
            'indexed_days_with_later_day_in_same_case': sum(dates[r][1] < latest[dates[r][0]] for r in indexed_days)}}


print(json.dumps(audit(), indent=2))
