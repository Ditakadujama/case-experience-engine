"""Audit real retrospective anchors against recorded snapshot availability."""
from collections import Counter
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,globals().get('STAGE','/data/.ce-remediation-20261111/candidate-d420b4dd9726')+'/src')
from case_experience.config import Settings
from case_experience.summary_source import SummarySource,parse_summary,FIELDS
from case_experience.temporal import split,BoundaryError

os.chdir('/data/case-experience-engine')
source=SummarySource(Settings.load())
target=globals().get('ANCHOR_COUNT',100)
assert isinstance(target,int) and 1<=target<=1000
rows=source.read('SELECT '+FIELDS+' FROM '+source.table+
    " WHERE summary_through_date IS NOT NULL ORDER BY SHA2(CONCAT('anchor-check-20261111:',id),256) LIMIT "+str(target*4))
counts=Counter()
samples=[]
seen=set()
for row in rows:
    if str(row['patient_id']) in seen:
        continue
    try:
        timeline=parse_summary(row)
    except (ValueError,BoundaryError):
        continue
    dates=sorted({event.occurred_at for event in timeline.events})
    if len(dates)<2:
        continue
    anchor=dates[len(dates)//2-1]
    past,future=split(timeline,anchor,allow_retrospective=True)
    late=sum(event.available_at>anchor for event in past)
    try:
        split(timeline,anchor,strict_availability=True)
    except BoundaryError:
        strict_rejected=True
    else:
        strict_rejected=False
    seen.add(str(row['patient_id']))
    counts['anchors_checked']+=1
    counts['anchors_with_later_snapshot_evidence']+=bool(late)
    counts['past_events_from_later_snapshot']+=late
    counts['strict_mode_rejected']+=strict_rejected
    samples.append({'sample':len(samples)+1,'past_events':len(past),'future_events':len(future),
        'past_events_recorded_in_later_snapshot':late,'strict_mode_rejected':strict_rejected,
        'availability_basis':'summary_snapshot_not_verified_first_availability'})
    if len(samples)==target:
        break
print(json.dumps({'counts':dict(counts),'samples':samples,'target_anchors':target,
    'scope':'summary snapshot timestamps cannot prove original historical visibility'},indent=2))
