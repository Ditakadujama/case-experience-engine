"""Copy an embedded vector index with SQLite online backup; never open its lock.

Runs on the server. Clinical vector payloads remain in a private server folder.
"""
import hashlib
import json
import os
from pathlib import Path
import pickle
import sqlite3
import sys

sys.path.insert(0,MATCHER_STAGE+'/src')
from clinical_matcher.config import Settings
from qdrant_client import QdrantClient

root=Path(__file__).resolve().parent
os.umask(0o077)
settings=Settings.load(Path('/data/clinical-trajectory-matcher'))
assert not settings.qdrant_url
source=Path(globals().get('SNAPSHOT_SOURCE',settings.qdrant_path))
destination=root/'index'
destination.mkdir(mode=0o700,exist_ok=False)
meta=(source/'meta.json').read_bytes()
meta_sha=hashlib.sha256(meta).hexdigest()
databases=sorted(source.rglob('*.sqlite'))
assert databases
records=[]

def rows_digest(connection,table):
    assert table.replace('_','').isalnum()
    sha=hashlib.sha256();count=0
    for row in connection.execute('SELECT * FROM "'+table+'" ORDER BY 1'):
        encoded=pickle.dumps(row,protocol=4)
        sha.update(len(encoded).to_bytes(8,'big'));sha.update(encoded);count+=1
    return count,sha.hexdigest()

for path in databases:
    assert path.is_relative_to(source/'collection') and not path.is_symlink()
    target=destination/path.relative_to(source)
    target.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=30) as reader,sqlite3.connect(target) as writer:
        reader.execute('PRAGMA query_only=ON');reader.execute('BEGIN')
        tables=[row[0] for row in reader.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        reader.backup(writer,pages=1024,sleep=.01)
        assert writer.execute('PRAGMA integrity_check').fetchone()==('ok',)
        for table in tables:
            original=rows_digest(reader,table);copied=rows_digest(writer,table)
            assert original==copied
            records.append({'relative_database':str(path.relative_to(source)),'table':table,
                            'rows':copied[0],'logical_rows_sha256':copied[1]})
        reader.rollback()
    target.chmod(0o600)
assert hashlib.sha256((source/'meta.json').read_bytes()).hexdigest()==meta_sha
(destination/'meta.json').write_bytes(meta)
(destination/'meta.json').chmod(0o600)
client=QdrantClient(path=str(destination))
try:
    points=client.get_collection(settings.qdrant_collection).points_count
finally:
    client.close()
result={'status':'FINISHED','method':'read-only SQLite online backup; row-byte logical comparison',
        'source_lock_untouched':True,'metadata_unchanged_during_copy':True,
        'collection_open_verified':True,'points':points,'index_path':str(destination),
        'metadata_sha256':meta_sha,'databases':records}
(root/'summary.json').write_text(json.dumps(result,indent=2))
print(json.dumps(result),flush=True)
