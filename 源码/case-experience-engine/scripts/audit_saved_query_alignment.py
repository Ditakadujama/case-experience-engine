"""Re-evaluate saved query facts against current indexed cases without model calls."""
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.engine import Engine
from clinical_matcher.models import Fact
from clinical_matcher.trajectory import align,build_frames,problem_comparison,CLINICAL_KINDS

root=Path('/data/case-experience-engine/long-budget-runs')
trace=max(root.glob('LONG_REPLAY*'),key=lambda p:p.stat().st_mtime)
record=json.loads((trace/'matcher_recall.json').read_text())
question=json.loads((trace/'00_question.json').read_text())
facts=[Fact.model_validate(value) for value in record['query_facts']]
focus=record['focus']
settings=Settings.load(Path('/data/clinical-trajectory-matcher'))
cases=Engine(settings,Store(settings)).load_recall_cases()
counts=Counter()
reasons=Counter()
query_status=Counter((f.kind,f.role,f.polarity,f.state) for f in facts if f.concept in focus)
qframes=build_frames(facts,focus)
for cid,case in cases.items():
    if case['patient_id']==question['query_patient_id'] or not case['facts']:continue
    counts['indexed_cases_examined']+=1
    available={f.concept for f in case['facts'] if f.kind in CLINICAL_KINDS and f.role=='current'}
    counts['cases_with_exact_focus_concept']+=bool(set(focus)&available)
    alignment=align(qframes,build_frames(case['facts'],focus),focus)
    for step in alignment.get('path',[]):
        for pair in step['pairs']:
            if pair['status']!='matched':
                reasons.update(pair.get('reasons',[]))
    problems=problem_comparison(facts,case['facts'],alignment,focus)
    window=alignment.get('candidate_window')
    if not window:counts['no_alignment_window']+=1
    elif alignment.get('coverage',0)<=0 and problems['matched']==0:counts['no_covered_problem']+=1
    else:counts['alignment_eligible_cases']+=1
print(json.dumps({'query_facts':len(facts),'focus_count':len(focus),'query_frames':len(qframes),
    'counts':dict(counts),'pair_reasons':dict(reasons),
    'query_statuses':[{'kind':key[0],'role':key[1],'polarity':key[2],'state':key[3],'count':count} for key,count in query_status.items()],'scope':'deterministic replay of saved query, current case index'},indent=2))
