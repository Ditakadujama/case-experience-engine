"""Freeze fifty real query states and compare four retrieval candidate pools."""
import asyncio
from collections import Counter
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from time import perf_counter
from importlib.metadata import version

root=Path('/data/clinical-trajectory-matcher')
directory=Path(__file__).parent
os.umask(0o077)
sys.path.insert(0,str(root/'src'))
sys.path.append(str(root/'.venv/lib/python3.12/site-packages'))
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.engine import Engine
from clinical_matcher.providers import Providers
from clinical_matcher.retrieval import HybridRetriever
from clinical_matcher.trajectory import focus_concepts
from clinical_matcher.vectors import _clients
from clinical_matcher.summary import PARSER_VERSION


def file_digest(path):
    value=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):value.update(chunk)
    return value.hexdigest()


def encode(value):
    if hasattr(value,'model_dump'):return value.model_dump(mode='json')
    raise TypeError(type(value).__name__)


class CapturedQueryProviders(Providers):
    async def embed(self,texts,query=False):
        result=await super().embed(texts,query=query)
        self.query_embeddings.append({'texts':list(texts),'query':query,'vectors':result,
            'provenance':'actual normalized provider result; existing model cache may be used'})
        return result

s=Settings.load(root)
store=Store(s)
cases=Engine(s,store).load_recall_cases()
case_file=directory/'case_fact_snapshots.private.jsonl'
with case_file.open('x') as stream:
    for cid,case in sorted(cases.items()):
        stream.write(json.dumps({'case_id':cid,**case},ensure_ascii=False,sort_keys=True,default=encode)+'\n')
queries=[]
seen=set()
for cid,case in sorted(cases.items(),key=lambda item:hashlib.sha256(('ablation-20261111:'+item[0]).encode()).hexdigest()):
    if case['input_kind']!='summary_day' or case['patient_id'] in seen:
        continue
    days=sorted({fact.archive_date for fact in case['facts']})
    for day in days:
        facts=[fact for fact in case['facts'] if fact.archive_date<=day]
        focus=focus_concepts(facts)
        if not focus:
            continue
        queries.append((cid,case,day,facts,focus))
        seen.add(case['patient_id'])
        break
    if len(queries)==50:
        break
if len(queries)!=50:
    raise ValueError('insufficient_unique_query_patients')
manifest={'protocol':'seeded current-source first observed usable clinical state',
    'query_count':len(queries),'configuration':s.fingerprint(),
    'analysis_scope':'retrospective_summary','source_projection':PARSER_VERSION,
    'case_snapshot_file':case_file.name,'case_snapshot_sha256':file_digest(case_file),
    'question_origin':'engineering query derived from recorded problems; not physician-authored questions',
    'source_cases':{cid:[(row['record_key'],row['content_hash']) for row in case['records']]
                    for cid,case in cases.items()},
    'queries':[{'sample':f'Q{i+1:03d}','query_case':cid,'anchor_date':str(day),
                'facts':[fact.model_dump(mode='json') for fact in facts],'focus':focus}
               for i,(cid,case,day,facts,focus) in enumerate(queries)]}
manifest_bytes=json.dumps(manifest,ensure_ascii=False,sort_keys=True).encode()
manifest_path=directory/'cohort.private.json'
manifest_path.write_bytes(manifest_bytes)
manifest_path.chmod(0o600)
manifest_hash=hashlib.sha256(manifest_bytes).hexdigest()

async def run(snapshot):
    settings=replace(s,qdrant_url='',qdrant_path=Path(snapshot))
    provider=CapturedQueryProviders(settings,store)
    retriever=HybridRetriever(provider,settings,settings.recall_per_channel)
    for index,(cid,query,day,facts,focus) in enumerate(queries):
        candidates={key:case for key,case in cases.items()
            if case['patient_id']!=query['patient_id'] and case['input_kind']=='summary_day' and case['facts']}
        start=perf_counter()
        provider.query_embeddings=[]
        async with asyncio.timeout(90):
            fused=await retriever.retrieve(facts,candidates,focus)
        embeddings_file=directory/(f'Q{index+1:03d}'+'.embeddings.private.json')
        embeddings_file.write_text(json.dumps(provider.query_embeddings,ensure_ascii=False))
        assert all(item['case_id'] in candidates for item in fused)
        pools={}
        for channel in ('vector','keyword','concept'):
            ranked=sorted((item for item in fused if channel in item['channels']),
                          key=lambda item:item['channels'][channel]['rank'])
            pools[channel]=[{'case_id':item['case_id'],**item['channels'][channel]} for item in ranked]
        pools['fusion']=[{'case_id':item['case_id'],'rank':rank+1,'score':item['fusion_score']}
                         for rank,item in enumerate(fused)]
        sets={key:{item['case_id'] for item in pool[:20]} for key,pool in pools.items()}
        overlap={}
        for left in sets:
            for right in sets:
                if left<right:
                    overlap[left+'_'+right]=len(sets[left]&sets[right])/max(len(sets[left]|sets[right]),1)
        record={'sample':f'Q{index+1:03d}','cohort_sha256':manifest_hash,'pools':pools,
                'query_embeddings_sha256':file_digest(embeddings_file),
                'top20_jaccard':overlap,'elapsed_ms':round((perf_counter()-start)*1000,3)}
        (directory/(record['sample']+'.json')).write_text(json.dumps(record,indent=2))
        print(json.dumps({'sample':record['sample'],'pool_sizes':{key:len(pool) for key,pool in pools.items()},
            'elapsed_ms':record['elapsed_ms']}),flush=True)

def execute_frozen_run():
    snapshot=directory/'vectors.private'
    snapshot.mkdir(mode=0o700)
    relative=Path('collection')/s.qdrant_collection/'storage.sqlite'
    destination=Path(snapshot)/relative
    destination.parent.mkdir(parents=True)
    shutil.copyfile(s.qdrant_path/'meta.json',Path(snapshot)/'meta.json')
    with closing(sqlite3.connect((s.qdrant_path/relative).as_uri()+'?mode=ro',uri=True,timeout=10)) as original:
        with closing(sqlite3.connect(destination)) as target:
            original.backup(target)
    try:
        asyncio.run(run(snapshot))
    finally:
        client=_clients.pop(('embedded',str(snapshot)),None)
        if client is not None:client.close()
    dependencies={name:version(name) for name in ('numpy','qdrant-client','pydantic')}
    code={name:file_digest(root/'src/clinical_matcher'/name)
        for name in ('retrieval.py','vectors.py','models.py','config.py')}
    frozen={'cohort_sha256':manifest_hash,'case_snapshot_sha256':file_digest(case_file),
        'vector_snapshot_dir':snapshot.name,'vector_files':{
            'meta.json':file_digest(snapshot/'meta.json'),str(relative):file_digest(snapshot/relative)},
        'configuration':s.fingerprint(),'recall_per_channel':s.recall_per_channel,
        'dependencies':dependencies,'code_sha256':code,
        'clinical_quality_labels':'NOT_PROVIDED','serving_weight_revisions':'NOT_VERIFIED'}
    (directory/'frozen_inputs_manifest.json').write_text(json.dumps(frozen,indent=2))


execute_frozen_run()
print(json.dumps({'status':'FINISHED','queries':len(queries),'cohort_sha256':manifest_hash,
    'quality_labels':'NOT_PROVIDED','clinical_quality_metrics':'NOT_COMPUTED'}),flush=True)
