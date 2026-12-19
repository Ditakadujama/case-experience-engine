"""Report the live handle and committed results for the three fixed regressions."""
from collections import Counter
import json
from pathlib import Path

root=Path('/data/.ce-remediation-20261111/targeted-candidate-replay-v9')
pid=int((root/'pid').read_text())
try:
    running=str(root/'run.py').encode() in (Path('/proc')/str(pid)/'cmdline').read_bytes().split(b'\0')
except FileNotFoundError:
    running=False
protocol=json.loads((root/'protocol.json').read_text())
assert protocol['selected_samples']==['Q012','Q030','Q031']
rows=[json.loads(path.read_text()) for path in sorted(root.glob('Q*.result.json'))]
assert len({row['sample'] for row in rows})==len(rows)
assert {row['sample'] for row in rows}<=set(protocol['selected_samples'])
print(json.dumps({'running':running,'pid':pid,'expected':protocol['queries'],
    'completed':len(rows),'answer_statuses':dict(Counter(row['status'] for row in rows)),
    'experience_statuses':dict(Counter(row.get('experience_status','NOT_REACHED') for row in rows)),
    'case_used':sum(row.get('experience_used') is True for row in rows),
    'results':rows,'summary':json.loads((root/'summary.json').read_text()) if (root/'summary.json').exists() else None}))
