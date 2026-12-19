import asyncio,sys,json,time
from pathlib import Path
d=Path(__file__).resolve().parents[1] / '源码'
sys.path.insert(0,str(d/'clinical-trajectory-matcher/src'))
from clinical_matcher import experience_recall as mod
from clinical_matcher.config import Settings,VALIDATION_VERSION
from clinical_matcher.models import ExperienceRecallRequest,ExtractedRecord
from unittest.mock import patch
class Done(Exception):pass
class NoLiveModel:
 async def chat(self,*args,**kwargs):raise AssertionError("unexpected model call")
async def run():
 folder=next(Path('/data/.ce-remediation-20261201/inner-coma-20261201-02/traces').glob('RECENT*'))
 req=ExperienceRecallRequest.model_validate_json((folder/'matcher_recall_request.json').read_text())
 facts=json.loads((folder/'matcher_recall.json').read_text())['query_facts']
 cache=mod.TransientExtracts()
 settings=Settings()
 real=mod.Extractor.extract
 calls=[]
 async def replay(self,row):
  if cache.entries and cache.key(row,settings.fingerprint()) in cache.entries:
   return await real(self,row)
  selected=[f for f in facts if f['record_key']==row.record_key]
  assert selected
  item=ExtractedRecord(record_key=row.record_key,configuration=settings.fingerprint(),facts=selected,validation_version=VALIDATION_VERSION,status='ready')
  cache.save_extract(row,item)
  calls.append(len(selected))
  return item
 observed=[]
 def capture(facts,*args):
  observed.append(mod.digest([f.model_dump(mode='json') for f in facts]))
  raise Done()
 results=[]
 with patch.object(mod.Extractor,'extract',replay),patch.object(mod,'task_focus',capture):
  for i in range(3):
   n=len(calls);hits=cache.hits;start=time.monotonic()
   try:await mod.recall(settings,None,NoLiveModel(),req,query_cache=cache)
   except Done:pass
   results.append(dict(round=i+1,simulated_extractions=len(calls)-n,hits=cache.hits-hits,ms=round((time.monotonic()-start)*1000,3)))
 assert len(set(observed))==1 and len(observed)==3 and len(calls)==2 and cache.hits==4
 print(json.dumps(dict(simulated_ready=True,rounds=results,identical_facts=True,facts=sum(calls))))
asyncio.run(run())