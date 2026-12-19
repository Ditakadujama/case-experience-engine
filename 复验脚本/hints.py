import json,sys
from pathlib import Path
d=Path(__file__).resolve().parents[1] / '源码'
sys.path.insert(0,str(d/'case-experience-engine/src'))
from case_experience.citation_hints import eligible_events,source_hints
runs=[]
for folder in Path('/data/.ce-remediation-20261201').glob('inner-coma-*/traces/RECENT*'):
 read=lambda n:json.loads((folder/(n+'.json')).read_text())
 bundle=read('10_final_input').get('CASE_EXPERIENCE')
 if not bundle:continue
 verified={(c['case_id'],topic) for c in read('04_applicability') if c['usable'] and not c['fatal_mismatch'] for topic in c['eligible_topics']}
 plan=read('01_case_plan')
 primary={r['topic'] for r in plan['comparison_requirements'] if r['priority']=='primary' and r['topic'] in plan['focus']}
 events=list(eligible_events(bundle,verified,primary))[:12]
 originals={}
 for file in folder.glob('model_original_fact_guard_*.json'):
  for msg in json.loads(file.read_text())['messages']:
   if msg['role']!='user':continue
   data=json.loads(msg['content'])
   for item in data.get('ORIGINAL_FIELDS',[]): originals[item['case_id'],item['date']]=item['records']
 hints=source_hints(events,originals)
 for h in hints:
  assert any(h['quote'] in r['text'] and h['version']==r['sha256'] for r in originals[h['case_id'],h['day']])
 runs.append(dict(trace=folder.name,events=len(events),with_fields=sum((u['case_id'],day) in originals for u,e,day in events),hints=len(hints)))
print(json.dumps(runs))
