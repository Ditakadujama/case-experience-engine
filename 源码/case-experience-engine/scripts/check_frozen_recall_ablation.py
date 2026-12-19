"""Read progress and aggregate four-pool overlap for the frozen recall cohort."""
import json
import os
from pathlib import Path
from statistics import mean
root=Path(os.environ.get('FROZEN_AUDIT_ROOT','/data/.ce-remediation-20261111/frozen-recall-ablation'))
pid=int((root/'pid').read_text())
proc=Path('/proc')/str(pid)
try:running=str(root/'run.py').encode() in (proc/'cmdline').read_bytes().split(b'\0')
except FileNotFoundError:running=False
results=[]
for file in sorted(root.glob('Q*.json')):
    if not (len(file.stem)==4 and file.stem[1:].isdigit()):
        continue
    results.append(json.loads(file.read_text()))
terminal=None
for line in (root/'run.private.log').read_text().splitlines():
    try:row=json.loads(line)
    except ValueError:continue
    if row.get('status')=='FINISHED':terminal=row
pairs=sorted({key for row in results for key in row['top20_jaccard']})
print(json.dumps({'running':running,'pid':pid,'completed_queries':len(results),
    'mean_pool_sizes':{channel:round(mean(len(row['pools'][channel]) for row in results),3)
        for channel in ('vector','keyword','concept','fusion')} if results else {},
    'mean_top20_jaccard':{key:round(mean(row['top20_jaccard'][key] for row in results),4) for key in pairs},
    'terminal':terminal},indent=2))
