"""Read-only negative access checks as the existing unprivileged OS account.

No account, login page, configuration, or patient data is changed. Response
bodies are discarded after checking JSON shape; only status/counts are returned.
"""
import json
import os
from pathlib import Path
import pwd
import subprocess
from dotenv import dotenv_values

assert os.geteuid()==0
account=pwd.getpwnam('nobody')
assert account.pw_uid!=0
project=Path('/data/case-experience-engine')
configured=dotenv_values(project/'.env').get('CE_RUNS_DIR') or 'runs'
runs=(project/configured).resolve()
assert runs.is_dir() and runs.is_relative_to(project)
child=r'''
import json,os,sys
from urllib.request import ProxyHandler,build_opener
from urllib.error import HTTPError
client=build_opener(ProxyHandler({}))
out={'effective_uid':os.geteuid(),'supplementary_groups':os.getgroups(),'http':{},'filesystem':{}}
for label,url in (
 ('experience_patient_catalog','http://127.0.0.1:8776/case-experience/v1/patients'),
 ('matcher_patient_catalog','http://127.0.0.1:8765/api/cases'),
 ('matcher_result_catalog','http://127.0.0.1:8765/api/results')):
 try:
  with client.open(url,timeout=15) as response:
   payload=json.load(response)
   out['http'][label]={'http':response.status,'nonempty_json':bool(payload),'authenticated_request':False}
 except HTTPError as exc:out['http'][label]={'http':exc.code,'authenticated_request':False}
 except Exception as exc:out['http'][label]={'error_type':type(exc).__name__}
for label,path,kind in (
 ('experience_configuration','/data/case-experience-engine/.env','file'),
 ('matcher_configuration','/data/clinical-trajectory-matcher/.env','file'),
 ('experience_trace_directory',sys.argv[1],'directory')):
 try:
  if kind=='file':
   descriptor=os.open(path,os.O_RDONLY);os.close(descriptor)
  else:
   with os.scandir(path) as entries:next(entries,None)
  out['filesystem'][label]='ACCESSIBLE'
 except Exception as exc:out['filesystem'][label]=type(exc).__name__
print(json.dumps(out))
'''
result=subprocess.run(['/usr/bin/python3','-c',child,str(runs)],user=account.pw_uid,
    group=account.pw_gid,extra_groups=[],cwd='/tmp',env={'PATH':'/usr/bin:/bin'},
    capture_output=True,text=True,timeout=65)
if result.returncode:
    print(json.dumps({'status':'CHECK_FAILED','exit_code':result.returncode}))
else:
    report=json.loads(result.stdout)
    assert report['effective_uid']==account.pw_uid and not report['supplementary_groups']
    report.update(scope='existing nobody account, read-only loopback HTTP and filesystem denial checks',
        accounts_created=False,login_function_added=False,
        application_access_control_established=False)
    print(json.dumps(report))
