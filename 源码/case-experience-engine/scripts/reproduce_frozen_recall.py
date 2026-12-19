"""Recompute frozen retrieval pools from captured facts/vectors with network blocked."""
import asyncio
from dataclasses import replace
import hashlib
from importlib.metadata import version
import json
import math
from pathlib import Path
import shutil
import socket
import sys
from tempfile import TemporaryDirectory

live=Path('/data/clinical-trajectory-matcher')
source_stage=Path(globals().get('SOURCE_STAGE',live))
sys.path.insert(0,str(source_stage/'src'))
sys.path.append(str(live/'.venv/lib/python3.12/site-packages'))
from clinical_matcher.config import Settings
from clinical_matcher.models import Fact
from clinical_matcher.retrieval import HybridRetriever
from clinical_matcher.vectors import _clients

root=Path(FROZEN_DIR)


def digest(path):
    value=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):value.update(chunk)
    return value.hexdigest()


async def replay():
    manifest=json.loads((root/'frozen_inputs_manifest.json').read_text())
    cohort_path=root/'cohort.private.json'
    assert digest(cohort_path)==manifest['cohort_sha256']
    cohort=json.loads(cohort_path.read_text())
    assert digest(root/cohort['case_snapshot_file'])==manifest['case_snapshot_sha256']
    for name,expected in manifest['code_sha256'].items():
        assert digest(source_stage/'src/clinical_matcher'/name)==expected
    for name,expected in manifest['dependencies'].items():assert version(name)==expected
    sealed=root/manifest['vector_snapshot_dir']
    for name,expected in manifest['vector_files'].items():assert digest(sealed/name)==expected
    settings=Settings.load(live)
    assert settings.fingerprint()==manifest['configuration']
    cases={}
    for line in (root/cohort['case_snapshot_file']).open():
        row=json.loads(line)
        row['facts']=[Fact.model_validate(fact) for fact in row['facts']]
        cases[row.pop('case_id')]=row
    # Block outgoing connections even if a future implementation tries to use
    # a service. Event-loop socketpairs and local index files still work.
    attempts=[]
    def forbidden(*args,**kwargs):
        attempts.append(True)
        raise RuntimeError('network_disabled_in_frozen_replay')
    original_connect,original_connect_ex=socket.socket.connect,socket.socket.connect_ex
    socket.socket.connect=forbidden;socket.socket.connect_ex=forbidden
    results=[]
    try:
        with TemporaryDirectory(prefix='recall-offline-',dir=root) as temporary:
            snapshot=Path(temporary)/'vectors'
            for name in manifest['vector_files']:
                target=snapshot/name;target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(sealed/name,target)
            options=replace(settings,qdrant_url='',qdrant_path=snapshot)
            for item in cohort['queries']:
                sample=item['sample']
                expected=json.loads((root/(sample+'.json')).read_text())
                embeddings=root/(sample+'.embeddings.private.json')
                assert digest(embeddings)==expected['query_embeddings_sha256']
                captured=json.loads(embeddings.read_text())
                class FrozenProvider:
                    async def embed(self,texts,query=False):
                        assert query and len(captured)==1
                        assert captured[0]['query'] is True and list(texts)==captured[0]['texts']
                        return captured[0]['vectors']
                retriever=HybridRetriever(FrozenProvider(),options,manifest['recall_per_channel'])
                facts=[Fact.model_validate(fact) for fact in item['facts']]
                query_patient=cases[item['query_case']]['patient_id']
                candidates={key:case for key,case in cases.items() if case['patient_id']!=query_patient
                    and case['input_kind']=='summary_day' and case['facts']}
                fused=await retriever.retrieve(facts,candidates,item['focus'])
                pools={}
                for channel in ('vector','keyword','concept'):
                    ranked=sorted((row for row in fused if channel in row['channels']),key=lambda row:row['channels'][channel]['rank'])
                    pools[channel]=[{'case_id':row['case_id'],**row['channels'][channel]} for row in ranked]
                pools['fusion']=[{'case_id':row['case_id'],'rank':rank+1,'score':row['fusion_score']} for rank,row in enumerate(fused)]
                equal=True
                for channel,pool in pools.items():
                    recorded=expected['pools'][channel]
                    equal &= len(pool)==len(recorded)
                    equal &= all(a['case_id']==b['case_id'] and a['rank']==b['rank']
                        and math.isclose(a['score'],b['score'],rel_tol=0,abs_tol=2e-6)
                        for a,b in zip(pool,recorded))
                results.append({'sample':sample,'pool_rankings_and_scores_match':equal})
                print(json.dumps(results[-1]),flush=True)
            client=_clients.pop(('embedded',str(snapshot)),None)
            if client is not None:client.close()
    finally:
        socket.socket.connect=original_connect;socket.socket.connect_ex=original_connect_ex
    assert not attempts
    return {'status':'FINISHED','queries':len(results),'matching_queries':sum(row['pool_rankings_and_scores_match'] for row in results),
        'network_connection_attempts':len(attempts),'all_match':all(row['pool_rankings_and_scores_match'] for row in results),
        'cohort_sha256':manifest['cohort_sha256'],'scope':'numerical retrieval replay only; no clinical quality labels'}


try:
    output=asyncio.run(replay())
except Exception as exc:
    output={'status':'FAILED','type':type(exc).__name__}
print(json.dumps(output),flush=True)
