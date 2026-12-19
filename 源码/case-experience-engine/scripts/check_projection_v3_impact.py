"""Read aggregate progress of the existing projection-v3 impact audit."""
import json
from pathlib import Path

root=Path('/data/.ce-remediation-20261111/projection-v3-impact')
pid=int((root/'pid').read_text())
try:
    proc=Path('/proc')/str(pid)
    running=str(root/'run.py').encode() in (proc/'cmdline').read_bytes().split(b'\0')
except FileNotFoundError:
    running=False
progress=None
for line in (root/'run.private.log').read_text().splitlines():
    try:row=json.loads(line)
    except ValueError:continue
    if row.get('status') in ('RUNNING','FINISHED','FAILED'):progress=row
print(json.dumps({'pid':pid,'running':running,'progress':progress},indent=2))
