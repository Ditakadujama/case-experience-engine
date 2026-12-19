"""Read source-bound decision reason audit progress, excluding raw notes."""
from collections import Counter
import json
from pathlib import Path
root=Path('/data/.ce-remediation-20261111/documented-decision-reasons')
pid=int((root/'pid').read_text());proc=Path('/proc')/str(pid)
try:running=str(root/'run.py').encode() in (proc/'cmdline').read_bytes().split(b'\0')
except FileNotFoundError:running=False
counts=Counter();terminal=None
for line in (root/'run.log').read_text().splitlines():
    try:row=json.loads(line)
    except ValueError:continue
    if row.get('status')=='FINISHED':terminal=row
    elif 'sample' in row:
        counts['processed']+=1
        if row.get('status')=='ERROR':counts['execution_failure']+=1
        elif not row.get('source_reference_valid'):counts['source_validation_failed']+=1
        else:counts['reason_documented' if row['reason_documented'] else 'reason_not_documented']+=1
print(json.dumps({'pid':pid,'running':running,'counts':dict(counts),'terminal':terminal}))
