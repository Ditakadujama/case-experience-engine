"""Check real matcher parent proofs against the experience source, without models."""
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
sys.path.insert(0,'/data/.ce-remediation-20261111/candidate-d420b4dd9726/src')
from clinical_matcher.config import Settings as MatcherSettings
from clinical_matcher.store import Store
from clinical_matcher.experience_recall import source_snapshot
from case_experience.config import Settings
from case_experience.summary_source import SummarySource

os.chdir('/data/case-experience-engine')
store=Store(MatcherSettings.load(Path('/data/clinical-trajectory-matcher')))
source=SummarySource(Settings.load())
frozen=Path('/data/.ce-remediation-20261111/frozen-recall-ablation-v2/case_fact_snapshots.private.jsonl')
counts=Counter()

async def main():
    seen=set()
    with frozen.open() as stream:
        for line in stream:
            row=json.loads(line)
            if not row['facts'] or row['input_kind']!='summary_day' or row['patient_id'] in seen:
                continue
            seen.add(row['patient_id'])
            counts['cases_checked']+=1
            try:
                indexed=source_snapshot(store,row)
                _,current=await source.get_with_snapshot(row['patient_id'])
                counts['complete_proofs_match']+=current=={key:indexed.get(key) for key in current}
                reference=indexed.get('indexed_source_reference',{})
                counts['immutable_parent_reference_present']+=bool(reference.get('record_key') and reference.get('content_hash'))
            except Exception as exc:
                counts['error_'+type(exc).__name__]+=1
            if counts['cases_checked']==50:break
    print(json.dumps({'status':'FINISHED','counts':dict(counts),'model_calls':0,
        'scope':'current real source proof equality and immutable parent binding; not clinical comparability'}))

asyncio.run(main())
