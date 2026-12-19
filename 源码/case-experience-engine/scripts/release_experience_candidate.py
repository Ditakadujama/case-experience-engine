"""Switch the loopback experience service to a verified candidate with rollback."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tarfile
import time
from urllib.request import build_opener, ProxyHandler, Request

from dotenv import dotenv_values

live = Path('/data/case-experience-engine')
root = Path('/data/.ce-remediation-20261110')
stage = root / ('candidate-' + SHA[:12])
archive = root / ('experience-' + SHA + '.tar.gz')
python = str(live / '.venv/bin/python')
target = 'case-experience-engine'
opener = build_opener(ProxyHandler({}))
base = 'http://127.0.0.1:8776'


def tmux(*args):
    return subprocess.check_output(['tmux', *args], text=True, timeout=8).strip()


def get(path, timeout=3):
    with opener.open(base + path, timeout=timeout) as response:
        return json.load(response)


def candidate_schema():
    return 'ComparisonRequirement' in get('/openapi.json')['components']['schemas']


def restart(env, expected):
    launch = directory / 'launch.private.json'
    fd = os.open(launch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as file:
        json.dump({'argv': argv, 'env': env}, file)
    loader = ('import json,os,sys; p=sys.argv[1]; d=json.load(open(p)); '
              'os.unlink(p); os.execve(d["argv"][0],d["argv"],d["env"])')
    try:
        tmux('respawn-pane', '-k', '-t', pane, '-c', str(live),
             shlex.join([python, '-c', loader, str(launch)]))
        for _ in range(24):
            time.sleep(.5)
            try:
                if get('/healthz').get('ok') and candidate_schema() == expected:
                    return True
            except (OSError, KeyError, ValueError):
                continue
        return False
    finally:
        launch.unlink(missing_ok=True)


if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA:
    raise ValueError('archive_changed')
with tarfile.open(archive) as package:
    files = {member.name for member in package.getmembers() if member.isfile()
             and member.name.startswith('src/')}
    if not files or files != {p.relative_to(stage).as_posix() for p in (stage/'src').rglob('*')
                              if p.is_file() and '__pycache__' not in p.parts}:
        raise ValueError('stage_file_set_changed')
    for name in files:
        with package.extractfile(name) as stream:
            if stream.read() != (stage / name).read_bytes():
                raise ValueError('stage_file_changed')
health = get('/healthz')
if health.get('mode') != 'live' or health.get('source_kind') != 'icu_summary' or candidate_schema():
    raise ValueError('unexpected_current_release')
pane, pid = tmux('display-message','-p','-t',target,'#{pane_id} #{pane_pid}').split()
proc = Path('/proc') / pid
argv = [os.fsdecode(value) for value in (proc/'cmdline').read_bytes().split(b'\0') if value]
if argv[0] != python or (proc/'cwd').resolve() != live:
    raise ValueError('unexpected_runtime')
original = dict(os.fsdecode(value).split('=',1) for value in
                (proc/'environ').read_bytes().split(b'\0') if b'=' in value)
original = {key:value for key,value in original.items() if not key.lower().endswith('_proxy')}
config = {**dotenv_values(live/'.env'), **original}
runs = live / (config.get('CE_RUNS_DIR') or 'runs')
now = time.time()
active = [p for p in runs.iterdir() if p.is_dir() and now-p.stat().st_mtime < 180
          and (p/'manifest.json').exists() and not (p/'response.json').exists()
          and not (p/'cross_check_response.json').exists()] if runs.exists() else []
if active:
    raise ValueError('recent_unfinished_experience_requests')
directory = root / ('experience-cutover-' + SHA[:12])
directory.mkdir(mode=0o700, exist_ok=False)
candidate = original | {'PYTHONPATH': str(stage/'src') + (os.pathsep+original['PYTHONPATH']
                                                          if original.get('PYTHONPATH') else '')}
try:
    if not restart(candidate, True):
        raise RuntimeError('candidate_start_failed')
    get('/case-experience/v1/source/profile', timeout=15)
    get('/case-experience/v1/matcher/health', timeout=20)
    body = {'query_patient_id':'SYNTHETIC_RELEASE_PROBE','query_anchor_time':'2026-01-01T08:00:00+08:00',
            'doctor_question':'工程验收探针','current_patient_key_context':{'patient_summary':'合成检查'},
            'analysis_scope':'strict_historical'}
    with opener.open(Request(base+'/case-experience/v1/build', json.dumps(body).encode(),
                     {'Content-Type':'application/json'}),timeout=8) as response:
        strict = json.load(response)
    if strict['status'] != 'FAILED' or '累计摘要不能' not in strict['reason']:
        raise RuntimeError('strict_scope_check_failed')
except Exception as exc:
    restored = restart(original, False)
    output = {'status':'ROLLED_BACK' if restored else 'ROLLBACK_HEALTH_FAILED',
              'failure':type(exc).__name__}
else:
    output = {'status':'DEPLOYED','candidate':str(stage),'archive_sha256':SHA,
              'health':'OK','source_profile':'OK','matcher_health':'OK','strict_scope_rejected':True}
(directory/'release.json').write_text(json.dumps(output, indent=2))
print(json.dumps(output))
