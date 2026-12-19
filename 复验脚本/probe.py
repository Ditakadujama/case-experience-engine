import sys,asyncio,json,time
from pathlib import Path
from dataclasses import replace
d=Path(__file__).resolve().parents[1] / '源码'
sys.path.insert(0,str(d/'clinical-trajectory-matcher/src'))
from clinical_matcher.experience_recall import TransientExtracts,Extractor,ArchiveRow,digest
from clinical_matcher.config import Settings
from clinical_matcher.providers import Providers
from datetime import date
class Usage:
 def usage(self,*args):pass
async def run():
 s=replace(Settings.load(Path('/data/clinical-trajectory-matcher')),provider_audit_dir=d/'audit')
 cache=TransientExtracts()
 provider=Providers(s,Usage())
 ex=Extractor(s,provider,cache)
 row=ArchiveRow(id='sample',patient_id='synthetic',archive_date=date(2026,1,1),source='external_query',fields={'progress_record':'患者发热，体温38.5℃，伴咳嗽。'})
 row.content_hash=digest(row.model_dump(exclude={'content_hash'}))
 results=[]
 for i in range(2):
  start=time.monotonic()
  item=await ex.extract(row)
  results.append(dict(status=item.status,ms=round((time.monotonic()-start)*1000,2),facts=len(item.facts),hits=cache.hits,denied=any('403' in x for x in item.warnings)))
  if item.status!='ready':break
 print(json.dumps(results),flush=True)
asyncio.run(run())