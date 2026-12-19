"""Load after audit_active_vectors definitions on the authorized matcher host."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

from clinical_matcher.engine import Engine
from clinical_matcher.models import ArchiveRow
from clinical_matcher.vectors import QdrantIndex, _clients


def rehearse(settings, expected, present):
    by_case = defaultdict(set)
    for point, (case, _, _) in expected.items():
        by_case[case].add(point)
    candidates = [(len(points), case) for case, points in by_case.items()
                  if len(points) <= 16 and points - present]
    if not candidates:
        return {'status': 'NO_BOUNDED_CASE'}
    _, case = min(candidates)
    expected_points = by_case[case]
    configuration = settings.fingerprint()
    db = pymysql.connect(host=settings.state_db_host, port=settings.state_db_port,
        user=settings.state_db_user, password=settings.state_db_password,
        database=settings.state_db_name, connect_timeout=8, read_timeout=30)
    with db, db.cursor() as cursor:
        cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        cursor.execute("""SELECT r.payload,e.payload FROM records r LEFT JOIN extracts e
            ON e.record_key=r.record_key AND e.content_hash=r.content_hash
            AND e.configuration=%s WHERE r.case_key=%s
            AND JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source'))=%s
            ORDER BY r.archive_date,r.record_key""",
            (configuration, case, settings.active_sources()[0]))
        pairs = cursor.fetchall()
        db.rollback()

    rows = [ArchiveRow.model_validate_json(raw) for raw, _ in pairs]
    extracts = {row.record_key: ExtractedRecord.model_validate_json(raw_extract)
                for row, (_, raw_extract) in zip(rows, pairs) if raw_extract}
    facts = [fact for row in rows if (extract := extracts.get(row.record_key))
             and extract.status in ('ready', 'partial') for fact in extract.facts]
    docs = documents(facts)
    planned = {str(uuid5(NAMESPACE_URL, f"{configuration}:{d['fact_id']}:{d['text']}"))
               for d in docs}
    if planned != expected_points:
        return {'status': 'SOURCE_CHANGED_DURING_PROBE'}
    calls = []

    async def run(isolated):
        store = SimpleNamespace(rows=lambda case_id, **kwargs: rows if case_id == case else [],
            get_extracts=lambda rows, config: extracts,
            usage=lambda role, *args: calls.append((role, args[-1])))
        engine = Engine(isolated, store)

        async def forbidden(*args, **kwargs):
            calls.append(('extraction', 'forbidden'))
            raise AssertionError('unexpected extraction')

        engine.extractor.extract = forbidden
        async with asyncio.timeout(40):
            result = await engine.build([case], vectors_only=True)
        index = QdrantIndex(isolated)
        points, offset = index.client.scroll(index.collection, limit=32, with_vectors=True)
        ids = {str(point.id) for point in points}
        if ids != planned or offset is not None or calls != [('embedding', 'ok')]:
            raise ValueError('repair_verification_failed')
        return {'status': 'OK', 'records': result['records'],
                'records_with_saved_facts': result['records_with_saved_facts'],
                'expected_points': len(planned), 'matching_points': len(ids),
                'missing_in_live_snapshot': len(planned - present),
                'vector_dimension': len(points[0].vector), 'embedding_calls': len(calls)}

    with TemporaryDirectory(prefix='bounded-real-vector-', dir='/data/.ce-remediation-20261110') as temp:
        isolated = replace(settings, qdrant_url='', qdrant_path=Path(temp),
                           qdrant_collection='isolated_repair', timeout=15)
        try:
            return asyncio.run(run(isolated))
        finally:
            client = _clients.pop(('embedded', str(isolated.qdrant_path)), None)
            if client is not None:
                client.close()
