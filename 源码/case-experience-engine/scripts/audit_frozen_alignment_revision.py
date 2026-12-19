"""Recheck saved query facts against fixed candidate facts across trajectory revisions."""
from collections import Counter
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys

baseline=Path('/data/.ce-remediation-20261111/candidate-a666204b3d57')
candidate=Path(TRAJECTORY_STAGE)
sys.path.insert(0,str(baseline/'src'))
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from clinical_matcher.models import Fact
from clinical_matcher import trajectory as previous

spec=importlib.util.spec_from_file_location('clinical_matcher._revision_audit',candidate/'src/clinical_matcher/trajectory.py')
updated=importlib.util.module_from_spec(spec)
sys.modules[spec.name]=updated
spec.loader.exec_module(updated)

replay=Path('/data/.ce-remediation-20261111/frozen-cohort-replay-v6')
frozen=Path('/data/.ce-remediation-20261111/frozen-recall-ablation-v2')
queries=[]
for path in sorted(replay.glob('Q*.result.json')):
    sample=json.loads(path.read_text())['sample']
    traces=list((replay/'traces').glob('FROZEN_V6_'+sample+'_*'))
    if len(traces)!=1 or not (traces[0]/'matcher_recall.json').is_file():
        continue
    payload=json.loads((traces[0]/'matcher_recall.json').read_text())
    if not payload.get('query_facts') or not payload.get('focus'):
        continue
    queries.append((sample,[Fact.model_validate(value) for value in payload['query_facts']],
                    payload['focus'],{value['case_id'] for value in payload['candidate_decisions']}))
needed=set().union(*(ids for _,_,_,ids in queries))
cases={}
with (frozen/'case_fact_snapshots.private.jsonl').open() as stream:
    for line in stream:
        case=json.loads(line)
        if case['case_id'] in needed:
            cases[case['case_id']]=[Fact.model_validate(value) for value in case['facts']]

totals=Counter()
rows=[]
for sample,query,focus,identifiers in queries:
    counts=Counter()
    before_query=previous.build_frames(query,focus)
    after_query=updated.build_frames(query,focus)
    for identifier in sorted(identifiers):
        if identifier not in cases:
            counts['candidate_snapshot_missing']+=1
            continue
        facts=cases[identifier]
        before=previous.build_frames(facts,focus)
        after=updated.build_frames(facts,focus)
        counts['candidate_pairs']+=1
        counts['changed_stage_count']+=len(before)!=len(after)
        try:
            old=previous.align(before_query,before,focus)
        except RuntimeError as exc:
            if str(exc)!='无法生成有限对齐路径':raise
            old=None
            counts['previous_unhandled_unalignable_candidate']+=1
        new=updated.align(after_query,after,focus)
        if old is None:
            counts['previous_failure_now_local_rejection']+=not new['available']
            counts['previous_failure_now_aligned']+=new['available']
        else:
            counts['changed_availability']+=old['available']!=new['available']
            counts['changed_alignment_score']+=old['score']!=new['score']
            counts['changed_alignment_window']+=old.get('candidate_window')!=new.get('candidate_window')
    totals.update(counts)
    rows.append({'sample':sample,'previous_query_stages':len(before_query),
                 'updated_query_stages':len(after_query),'counts':dict(counts)})
print(json.dumps({'queries':len(queries),'counts':dict(totals),'rows':rows,
    'candidate_source_sha256':hashlib.sha256((candidate/'src/clinical_matcher/trajectory.py').read_bytes()).hexdigest(),
    'scope':'saved real query facts versus frozen candidate facts; no model calls, score threshold or acceptance change'},indent=2))
