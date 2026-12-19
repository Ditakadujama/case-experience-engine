"""Restore the existing matcher after a verified stopped listener and missing session."""
import hashlib
import json
from pathlib import Path
import shlex
import socket
import subprocess
import time
from urllib.request import build_opener, ProxyHandler
from uuid import uuid4

live=Path('/data/clinical-trajectory-matcher')
target='clinical-trajectory-matcher'
with socket.socket() as client:
    client.settimeout(2)
    if client.connect_ex(('127.0.0.1',8765))==0:
        raise ValueError('matcher_listener_already_running')
session=subprocess.run(['tmux','has-session','-t',target],capture_output=True,timeout=8)
if session.returncode==0:
    raise ValueError('matcher_session_exists_inspect_instead_of_restart')
before={name:hashlib.sha256((live/'src/clinical_matcher'/name).read_bytes()).hexdigest()
    for name in ('engine.py','store.py','experience_recall.py','summary.py','vectors.py')}
directory=Path('/data/.ce-remediation-20261111')/('matcher-recovery-'+uuid4().hex[:12])
directory.mkdir(mode=0o700)
command=['env']
for name in ('HTTP_PROXY','http_proxy','HTTPS_PROXY','https_proxy','ALL_PROXY','all_proxy','FTP_PROXY','ftp_proxy'):
    command.extend(['-u',name])
command.extend(['PYTHONPATH='+str(live/'src'),str(live/'.venv/bin/python'),'-m','clinical_matcher.cli','serve'])
subprocess.run(['tmux','new-session','-d','-s',target,'-c',str(live),shlex.join(command)],check=True,timeout=8)
opener=build_opener(ProxyHandler({}))
healthy=False
for _ in range(40):
    try:
        with opener.open('http://127.0.0.1:8765/api/healthz',timeout=2) as response:
            healthy=response.status==200
    except Exception:
        pass
    if healthy:break
    time.sleep(.5)
after={name:hashlib.sha256((live/'src/clinical_matcher'/name).read_bytes()).hexdigest() for name in before}
pid=subprocess.check_output(['tmux','display-message','-p','-t',target,'#{pane_pid}'],text=True,timeout=8).strip()
result={'status':'RESTORED' if healthy else 'STARTED_HEALTH_UNCONFIRMED','pid':int(pid),
    'source_unchanged':before==after,'source_sha256':after,'directory':str(directory)}
(directory/'recovery.json').write_text(json.dumps(result,indent=2))
print(json.dumps(result))
