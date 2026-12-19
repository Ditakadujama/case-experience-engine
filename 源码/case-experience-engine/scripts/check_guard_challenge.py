"""Read the active guard challenge's aggregate outcome."""
from collections import Counter
import json
from pathlib import Path
root=Path('/data/.ce-remediation-20261111/guard-challenge')
pid=int((root/'pid').read_text())
proc=Path('/proc')/str(pid)
try:
    running=(str(root/'run.py').encode() in (proc/'cmdline').read_bytes().split(b'\0')
             and (proc/'stat').read_text().split(') ',1)[1].split()[0]!='Z')
except FileNotFoundError:
    running=False
counts=Counter()
misses=[]
terminal=None
for line in (root/'run.log').read_text().splitlines():
    try:
        row=json.loads(line)
    except ValueError:
        continue
    if row.get('status')=='FINISHED':
        terminal=row
    elif row.get('status')=='ERROR':
        counts['execution_failures']+=1
    elif 'passed' in row:
        flag=row.get('expected_error')
        counts['errors_detected' if flag and row['passed'] else 'errors_missed' if flag
               else 'controls_passed' if row['passed'] else 'controls_rejected']+=1
        if not row['passed']:
            misses.append(row)
print(json.dumps({'running':running,'pid':pid,'counts':dict(counts),'failures':misses,'terminal':terminal}))
