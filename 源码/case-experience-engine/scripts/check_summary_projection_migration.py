"""Check the durable matcher migration process, without returning medical data."""
import json
import os
from pathlib import Path

root=Path(os.environ.get('PROJECTION_MIGRATION_ROOT','/data/.ce-remediation-20261110/active-projection-migration'))
pid=int((root/'pid').read_text())
proc=Path('/proc')/str(pid)
try:
    running=(str(root/'run.py').encode() in (proc/'cmdline').read_bytes().split(b'\0')
             and (proc/'stat').read_text().split(') ',1)[1].split()[0] != 'Z')
except FileNotFoundError:
    running=False
log=(root/'run.log').read_text()
lines=log.splitlines()
progress={}
for index,line in reversed(list(enumerate(lines))):
    if not line.startswith('{'):
        continue
    try:
        value,_=json.JSONDecoder().raw_decode('\n'.join(lines[index:]))
    except ValueError:
        continue
    if value.get('status') in ('RUNNING','OK'):
        progress=value
        break
print(json.dumps({'running':running,'pid':pid,'progress':progress}))
