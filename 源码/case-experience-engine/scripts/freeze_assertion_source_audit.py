"""Select 50 actual comparable-case assertions without reading support labels.

The selected clinical text and identities stay in a private server directory.
These are assertions, not 50 distinct patients or 50 EvidenceSlice objects.
"""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import random
import re

root=Path(__file__).resolve().parent
os.umask(0o077)
base=Path('/data/.ce-remediation-20261111')
specifications=[
    ('checkpoint_original',base/'saved-aggregation-contract-v1', 'validated_bundle.json',
     base/'frozen-cohort-replay-v6/traces','FROZEN_V6_Q031_*','original'),
    ('checkpoint_coverage',base/'saved-aggregation-coverage-v1', 'validated_bundle.json',
     base/'q031-complete-candidate-v1/traces','Q031_COMPLETE_CANDIDATE_*','coverage'),
    ('standalone_slice',base/'comparable-slice-extraction-v1', 'evidence_units.json',None,None,None),
]
population=[]
for group,parent,filename,originals,pattern,preparation_trace in specifications:
    assert json.loads((parent/'summary.json').read_text())['status']=='FINISHED'
    for path in sorted((parent/'traces').glob('*/'+filename)):
        trace=path.parent
        timeline_path=trace/'raw_timelines.json'
        if originals is not None:
            matching=[candidate for candidate in originals.glob(pattern) if candidate.is_dir()]
            assert len(matching)==1
            timeline_path=matching[0]/'raw_timelines.json'
        timelines={item['case_id']:item for item in json.loads(timeline_path.read_text())}
        for unit in json.loads(path.read_text())['case_evidence_units']:
            timeline=timelines[unit['case_id']]
            signature=[timeline['patient_id'],re.sub(r'\s+','',unit['text']),
                sorted((event['event_id'],event['occurred_at'],
                        tuple(sorted(ref['version'] for ref in event['source_refs'])))
                       for event in unit['events'] if event['relative_hours']>0)]
            key=hashlib.sha256(json.dumps(signature,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
            population.append({'assertion_signature':key,'group':group,'unit':unit,'timeline':timeline,
                'preparation_trace':preparation_trace or trace.name,
                'source_files':{str(source):hashlib.sha256(source.read_bytes()).hexdigest()
                                for source in (path,timeline_path)}})
unique={}
for row in population:unique.setdefault(row['assertion_signature'],row)
seed=20261112
ordered=[unique[key] for key in sorted(unique)]
random.Random(seed).shuffle(ordered)
selected=ordered[:50]
for index,row in enumerate(selected,1):row['sample']=f'A{index:03d}'
pool=root/'population.private.json';pool.write_text(json.dumps(population,ensure_ascii=False,indent=2))
sample=root/'selected.private.json';sample.write_text(json.dumps(selected,ensure_ascii=False,indent=2))
summary={'status':'FINISHED' if len(selected)==50 else 'INSUFFICIENT_POOL',
    'population_assertions':len(population),'unique_exact_claim_source_signatures':len(unique),
    'exact_duplicates_removed':len(population)-len(unique),'selected_assertions':len(selected),'seed':seed,
    'population_groups':dict(Counter(row['group'] for row in population)),
    'selected_groups':dict(Counter(row['group'] for row in selected)),
    'selected_source_patient_keys':len({row['timeline']['patient_id'] for row in selected}),
    'selected_source_case_keys':len({row['unit']['case_id'] for row in selected}),
    'no_support_verdict_files_read':True,
    'selection_sha256':hashlib.sha256(sample.read_bytes()).hexdigest(),
    'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    'scope':'50 assertion source audit from recorded comparable-case stages; not 50 patients, 50 Slices, end-to-end success or clinical-quality evaluation'}
(root/'summary.json').write_text(json.dumps(summary,indent=2))
print(json.dumps(summary),flush=True)
