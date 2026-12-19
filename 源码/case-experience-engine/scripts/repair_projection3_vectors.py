"""Back up the embedded index, fill missing active points, then prune active orphans."""
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import sys
from uuid import NAMESPACE_URL, uuid5

os.umask(0o077)
directory=Path(__file__).parent
sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
from clinical_matcher.config import Settings
from clinical_matcher.engine import Engine
from clinical_matcher.store import Store
from clinical_matcher.providers import Providers
from clinical_matcher.retrieval import documents
from qdrant_client import QdrantClient,models


def file_digest(path):
    value=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):value.update(chunk)
    return value.hexdigest()


async def main():
    phase='preflight'
    try:
        with socket.socket() as connection:
            connection.settimeout(2)
            assert connection.connect_ex(('127.0.0.1',8765))!=0
        settings=Settings.load(Path('/data/clinical-trajectory-matcher'))
        assert not settings.qdrant_url
        configuration=settings.fingerprint()
        store=Store(settings)
        cases=Engine(settings,store).load_recall_cases()
        assert sum(len(case['facts']) for case in cases.values())==EXPECTED_FACTS
        expected={}
        for case_id,case in cases.items():
            for doc in documents(case['facts']):
                identifier=str(uuid5(NAMESPACE_URL,f"{configuration}:{doc['fact_id']}:{doc['text']}"))
                expected[identifier]={**doc,'case_id':case_id}
        assert len(expected)==EXPECTED_POINTS
        active=set(cases)
        condition=models.Filter(must=[models.FieldCondition(key='configuration',match=models.MatchValue(value=configuration))])
        with closing(QdrantClient(path=str(settings.qdrant_path))) as client:
            def scan():
                result={};offset=None
                while True:
                    points,offset=client.scroll(settings.qdrant_collection,limit=1000,
                        scroll_filter=condition,offset=offset,with_vectors=False,with_payload=True)
                    result.update((str(point.id),point.payload or {}) for point in points)
                    if offset is None:return result
            existing=scan()
            missing=[key for key,doc in expected.items() if key not in existing or
                (existing[key].get('case_id'),existing[key].get('fact_id'))!=(doc['case_id'],doc['fact_id'])]
            obsolete=[key for key,payload in existing.items() if key not in expected and payload.get('case_id') in active]
            assert len(missing)==EXPECTED_MISSING
            phase='backup'
            relative=Path('collection')/settings.qdrant_collection/'storage.sqlite'
            source=settings.qdrant_path/relative
            assert shutil.disk_usage(directory).free>source.stat().st_size*2+100*1024*1024
            backup=directory/'qdrant-before'
            target=backup/relative;target.parent.mkdir(parents=True,mode=0o700)
            shutil.copy2(settings.qdrant_path/'meta.json',backup/'meta.json')
            with (closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)) as read,
                    closing(sqlite3.connect(target)) as write):
                read.backup(write)
            plan={'configuration':configuration,'expected_points':len(expected),
                'upsert_expected_ids':missing,'delete_active_obsolete_ids':obsolete,
                'retained_other_case_ids':sum(key not in expected and payload.get('case_id') not in active for key,payload in existing.items()),
                'backup_sha256':file_digest(target)}
            (directory/'plan.private.json').write_text(json.dumps(plan,indent=2))
            print(json.dumps({'status':'BACKED_UP','missing':len(missing),'active_obsolete':len(obsolete)}),flush=True)
            phase='embedding_and_upsert'
            if missing:
                docs=[expected[key] for key in missing]
                vectors=await asyncio.wait_for(Providers(settings,store).embed([doc['text'] for doc in docs]),180)
                dimension=client.get_collection(settings.qdrant_collection).config.params.vectors.size
                assert len(vectors)==len(docs) and all(len(vector)==dimension for vector in vectors)
                result=client.upsert(settings.qdrant_collection,[models.PointStruct(id=key,vector=vector,
                    payload={'configuration':configuration,'case_id':doc['case_id'],'fact_id':doc['fact_id'],'concept':doc['concept']})
                    for key,doc,vector in zip(missing,docs,vectors,strict=True)],wait=True)
                assert result.status==models.UpdateStatus.COMPLETED
                verified=client.retrieve(settings.qdrant_collection,missing,with_vectors=False,with_payload=True)
                assert {str(point.id) for point in verified}==set(missing)
                for point in verified:
                    doc=expected[str(point.id)]
                    assert (point.payload.get('case_id'),point.payload.get('fact_id'))==(doc['case_id'],doc['fact_id'])
            phase='prune_active_obsolete'
            for offset in range(0,len(obsolete),500):
                result=client.delete(settings.qdrant_collection,models.PointIdsList(points=obsolete[offset:offset+500]),wait=True)
                assert result.status==models.UpdateStatus.COMPLETED
            phase='verify'
            after=scan()
            assert all(key in after and (after[key].get('case_id'),after[key].get('fact_id'))==
                (doc['case_id'],doc['fact_id']) for key,doc in expected.items())
            assert not any(key not in expected and payload.get('case_id') in active for key,payload in after.items())
        return {'status':'FINISHED','expected_points':len(expected),'upserted':len(missing),'active_obsolete_removed':len(obsolete),
            'retained_other_case_points':plan['retained_other_case_ids'],'backup_sha256':plan['backup_sha256'],
            'upsert_verified_before_delete':True,'active_expected_missing':0}
    except Exception as exc:
        return {'status':'FAILED','phase':phase,'type':type(exc).__name__}


result=asyncio.run(main())
(directory/'result.json').write_text(json.dumps(result,indent=2))
print(json.dumps(result),flush=True)
