import asyncio
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory

from clinical_matcher.config import Settings, VALIDATION_VERSION
from clinical_matcher.engine import Engine
from clinical_matcher.extract import segments, validate_fact
from clinical_matcher.models import ArchiveRow, ExtractedRecord
from clinical_matcher.vectors import QdrantIndex

async def main():
    with TemporaryDirectory(prefix='embedding-rehearsal-', dir=Path.cwd()) as directory:
        settings = replace(Settings.load(Path('/data/clinical-trajectory-matcher')),
            qdrant_url='', qdrant_path=Path(directory), qdrant_collection='synthetic_repair',
            timeout=15)
        row = ArchiveRow(id='SYNTHETIC_VECTOR_TEST', patient_id='SYNTHETIC',
            archive_date=date(2026,1,1), content_hash='synthetic-v1',
            fields={'progress_record':'合成测试：呼吸困难。'})
        fact = validate_fact({'field':'progress_record','quote':'呼吸困难','kind':'symptom',
            'concept':'呼吸困难','raw_concept':'呼吸困难'},row,segments(row,7000)[0])
        extraction = ExtractedRecord(record_key=row.record_key, configuration=settings.fingerprint(),
            validation_version=VALIDATION_VERSION,facts=[fact])
        calls = []
        store = SimpleNamespace(rows=lambda case_id, **kwargs: [row] if case_id == row.case_key else [],
            get_extracts=lambda rows, config: {row.record_key:extraction},
            usage=lambda role, *args: calls.append((role,args[-1])))
        engine = Engine(settings, store)
        async def forbid(*args, **kwargs):
            raise AssertionError('unexpected extraction')
        engine.extractor.extract = forbid
        try:
            async with asyncio.timeout(25):
                result = await engine.build([row.case_key], vectors_only=True)
            index = QdrantIndex(settings)
            points, _ = index.client.scroll(index.collection,with_vectors=True)
            assert len(points) == result['vectors'] == 1
            assert calls == [('embedding','ok')]
            hits = index.search(points[0].vector, settings.fingerprint(), 1, {fact.id})
            assert len(hits) == 1 and hits[0].id == points[0].id
            return {'status':'OK','vector_dimension':len(points[0].vector),
                'matching_query_hits':len(hits),'model_calls':len(calls),'build':result}
        finally:
            from clinical_matcher.vectors import _clients
            client = _clients.pop(('embedded',str(settings.qdrant_path)), None)
            if client is not None:
                client.close()

try:
    print(json.dumps(asyncio.run(main())))
except Exception as exc:
    print(json.dumps({'status':'FAILED','error_type':type(exc).__name__}))
    raise SystemExit(1)
