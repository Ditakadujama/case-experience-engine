"""Read aggregate state of the real-case live replay."""
import json
from pathlib import Path
root=Path('/data/.ce-remediation-20261111/indexed-case-replay')
pid=int((root/'pid').read_text())
proc=Path('/proc')/str(pid)
try:
    running=(str(root/'run.py').encode() in (proc/'cmdline').read_bytes().split(b'\0')
             and (proc/'stat').read_text().split(') ',1)[1].split()[0]!='Z')
except FileNotFoundError:
    running=False
rows=[]
terminal=None
for line in (root/'run.private.log').read_text().splitlines():
    try:
        value=json.loads(line)
    except ValueError:
        continue
    if value.get('status')=='FINISHED':
        terminal=value
    elif 'sample' in value:
        public={key:value[key] for key in ('sample','status','has_answer','experience_status',
            'experience_used','fixed_knowledge_status','trace_id','type','code') if key in value}
        public['counts']={key:count for key,count in value.get('counts',{}).items()
                          if isinstance(count,(int,float))}
        rows.append(public)
print(json.dumps({'running':running,'pid':pid,'results':rows,'terminal':terminal}))
