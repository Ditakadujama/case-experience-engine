"""Read-only access and file privacy inventory on the authorized server."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from urllib.request import ProxyHandler, build_opener
from urllib.error import HTTPError
from dotenv import dotenv_values

opener=build_opener(ProxyHandler({}))
out={'anonymous_loopback_checks':{},'filesystem':{},'proxy_config':[]}
for label,url in (
    ('experience_context_catalog','http://127.0.0.1:8776/case-experience/v1/patients'),
    ('experience_latest_result','http://127.0.0.1:8776/case-experience/v1/results/latest-successful'),
    ('matcher_case_catalog','http://127.0.0.1:8765/api/cases'),
    ('matcher_result_catalog','http://127.0.0.1:8765/api/results')):
    try:
        with opener.open(url,timeout=15) as response:
            data=json.load(response)
            out['anonymous_loopback_checks'][label]={'http':response.status,
                'returns_nonempty_data':bool(data)}
    except HTTPError as exc:
        out['anonymous_loopback_checks'][label]={'http':exc.code}
    except Exception as exc:
        out['anonymous_loopback_checks'][label]={'error_type':type(exc).__name__}
for project in ('case-experience-engine','clinical-trajectory-matcher'):
    root=Path('/data')/project
    settings=dotenv_values(root/'.env')
    files={'environment':root/'.env'}
    if project=='case-experience-engine':
        runs=root/(settings.get('CE_RUNS_DIR') or 'runs')
        traces=sorted([p for p in runs.iterdir() if p.is_dir()],key=lambda p:p.stat().st_mtime,reverse=True)[:20]
        files['runs_directory']=runs
        modes={}
        for trace in traces:
            for file in trace.glob('*.json'):
                mode=stat.S_IMODE(file.stat().st_mode)
                modes[str(oct(mode))]=modes.get(str(oct(mode)),0)+1
        out['sample_trace_json_modes']=modes
        out['sample_trace_directories']=len(traces)
    out['filesystem'][project]={name:{'exists':path.exists(),
        'mode':oct(stat.S_IMODE(path.stat().st_mode)) if path.exists() else None}
        for name,path in files.items()}
listeners=subprocess.run(['ss','-lnt'],capture_output=True,text=True,timeout=5)
out['service_listeners']=[line.split()[3] for line in listeners.stdout.splitlines()
    if re.search(r':(?:8765|8776)\s',line)]
for root in (Path('/etc/nginx'),Path('/etc/apache2')):
    if not root.exists():continue
    for path in root.rglob('*'):
        if not path.is_file() or path.is_symlink():continue
        try:text=path.read_text()
        except (UnicodeError,OSError):continue
        if '8776' not in text and '8765' not in text:continue
        out['proxy_config'].append({'file':str(path),'contains_basic_auth':'auth_basic' in text,
            'contains_auth_request':'auth_request' in text,
            'contains_ip_access_rules':bool(re.search(r'\b(?:allow|deny)\s',text))})
print(json.dumps(out,indent=2))
