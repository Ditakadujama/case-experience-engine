"""Enable the existing internal fixed evidence service and check a synthetic answer."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import time
from urllib.request import ProxyHandler, Request, build_opener

from dotenv import dotenv_values

live = Path('/data/case-experience-engine')
env_path = live / '.env'
stage_root = Path('/data/.ce-remediation-20261110')
base = 'http://127.0.0.1:8776'
python = str(live / '.venv/bin/python')
opener = build_opener(ProxyHandler({}))
question = '脓毒症风险评估的证据来源与适用条件是什么？'


def http(url, payload=None, timeout=10):
    req = Request(url, None if payload is None else json.dumps(payload).encode(),
                  {'Content-Type':'application/json'})
    with opener.open(req, timeout=timeout) as response:
        return json.load(response)


def tmux(*args):
    return subprocess.check_output(['tmux', *args], text=True, timeout=8).strip()


def write_private(path, body):
    temp = path.with_name(path.name+'.knowledge-tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd,'wb') as stream:
        stream.write(body)
    os.replace(temp,path)


def restart(environment):
    launch = backup / 'launch.private.json'
    write_private(launch,json.dumps({'argv':argv,'env':environment}).encode())
    loader = ('import json,os,sys; p=sys.argv[1]; d=json.load(open(p)); '
              'os.unlink(p); os.execve(d["argv"][0],d["argv"],d["env"])')
    try:
        tmux('respawn-pane','-k','-t',pane,'-c',str(live),
             shlex.join([python,'-c',loader,str(launch)]))
        for _ in range(20):
            time.sleep(.5)
            try:
                if http(base+'/healthz', timeout=2).get('ok'):
                    return True
            except OSError:
                continue
        return False
    finally:
        launch.unlink(missing_ok=True)


upstream = dotenv_values('/data/sepsis_ai/sepsis_ai_back/.env')
url = (upstream.get('KNOWLEDGE_BASE_SERVICE_URL') or 'http://127.0.0.1:8000').rstrip('/')
from urllib.parse import urlsplit
parsed = urlsplit(url)
if (parsed.scheme not in ('http','https') or parsed.hostname != '127.0.0.1'
        or parsed.username or parsed.password or parsed.query or parsed.fragment):
    raise ValueError('fixed_service_address_changed')
preflight = http(url+'/api/evidence',{'question':question})
if type(preflight.get('count')) is not int or preflight['count'] <= 0 or preflight['count'] != len(preflight.get('evidence',[])):
    raise ValueError('invalid_fixed_service_response')
schema = http(base+'/openapi.json')
if 'ComparisonRequirement' not in schema['components']['schemas']:
    raise ValueError('unexpected_experience_release')
pane,pid = tmux('display-message','-p','-t','case-experience-engine','#{pane_id} #{pane_pid}').split()
proc = Path('/proc') / pid
argv = [os.fsdecode(x) for x in (proc/'cmdline').read_bytes().split(b'\0') if x]
if argv[0] != python or (proc/'cwd').resolve() != live:
    raise ValueError('unexpected_runtime')
environment = dict(os.fsdecode(x).split('=',1) for x in
                   (proc/'environ').read_bytes().split(b'\0') if b'=' in x)
environment = {k:v for k,v in environment.items() if not k.lower().endswith('_proxy')}
settings = {**dotenv_values(env_path),**environment}
if settings.get('CE_FIXED_KNOWLEDGE_URL'):
    raise ValueError('fixed_service_already_configured')
runs = live / (settings.get('CE_RUNS_DIR') or 'runs')
now = time.time()
if any(p.is_dir() and now-p.stat().st_mtime < 180 and (p/'manifest.json').exists()
       and not (p/'response.json').exists() and not (p/'cross_check_response.json').exists()
       for p in runs.iterdir()):
    raise ValueError('recent_unfinished_experience_requests')

backup = stage_root / ('fixed-knowledge-before-' + str(int(now)))
backup.mkdir(mode=0o700)
original = env_path.read_bytes()
write_private(backup/'.env.private',original)
configured = original.rstrip(b'\n')+b'\nCE_FIXED_KNOWLEDGE_URL='+url.encode()+b'\n'
try:
    write_private(env_path,configured)
    candidate = environment | {'CE_FIXED_KNOWLEDGE_URL':url}
    if not restart(candidate):
        raise RuntimeError('startup_failed')
    body={'query_patient_id':'SYNTHETIC_FIXED_PROBE','query_anchor_time':'2026-01-01T08:00:00+08:00',
          'doctor_question':question,'use_case':False,
          'current_patient_key_context':{'patient_summary':'这是合成工程检查，无真实患者信息。'}}
    result=http(base+'/case-experience/v1/answer',body,timeout=90)
    trace=runs/result['trace_id']
    final=json.loads((trace/'10_final_input.json').read_text())
    if (result.get('fixed_knowledge_status')!='AVAILABLE'
            or not final.get('FIXED_KNOWLEDGE') or 'CASE_EXPERIENCE' in final):
        raise RuntimeError('knowledge_input_verification_failed')
except Exception as exc:
    write_private(env_path,original)
    healthy=restart(environment)
    output={'status':'ROLLED_BACK' if healthy else 'ROLLBACK_HEALTH_FAILED',
            'failure':type(exc).__name__}
else:
    metadata=final.get('FIXED_KNOWLEDGE_SOURCES',[])
    output={'status':'ENABLED','preflight_count':preflight['count'],
        'answer_status':result['status'],'trace_id':result['trace_id'],
        'fixed_knowledge_status':result['fixed_knowledge_status'],
        'final_input_evidence_count':len(final['FIXED_KNOWLEDGE']),
        'with_source_hash':sum(bool(item.get('content_sha256')) for item in metadata),
        'with_five_layer_metadata':sum(all(item.get(key) for key in
            ('layer_nodes','retrieval_path','source_version')) for item in metadata)}
(backup/'verification.json').write_text(json.dumps(output,indent=2))
print(json.dumps(output))
