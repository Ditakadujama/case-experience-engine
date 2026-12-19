"""Publish four verified vector repair modules on the authorized matcher host."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from urllib.request import build_opener, ProxyHandler

import pymysql

live = Path('/data/clinical-trajectory-matcher')
root = Path('/data/.ce-remediation-20261110')
stage = root / ('matcher-' + SHA[:16])
archive = root / ('matcher-' + SHA + '.tar.gz')
modules = ('app.py', 'engine.py', 'models.py', 'vectors.py')
relative = Path('src/clinical_matcher')
target = 'clinical-trajectory-matcher'
python = str(live / '.venv/bin/python')
opener = build_opener(ProxyHandler({}))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tmux(*args):
    return subprocess.check_output(['tmux', *args], text=True, timeout=6).strip()


def request(path):
    with opener.open('http://127.0.0.1:8765' + path, timeout=2) as response:
        return json.load(response)


def ensure_idle():
    with closing(pymysql.connect(host=settings.state_db_host, port=settings.state_db_port,
            user=settings.state_db_user, password=settings.state_db_password,
            database=settings.state_db_name, connect_timeout=6, read_timeout=6)) as db:
        with db.cursor() as cursor:
            cursor.execute('START TRANSACTION READ ONLY')
            cursor.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('running','queued')")
            if cursor.fetchone()[0]:
                raise ValueError('active_jobs')
        db.rollback()


def install(source):
    for name in modules:
        destination = live / relative / name
        temporary = destination.with_suffix('.release-tmp')
        shutil.copy2(source / name, temporary)
        os.replace(temporary, destination)


def restart(expect_vectors_only):
    launch = backup / 'launch.private.json'
    fd = os.open(launch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump({'argv': argv, 'env': environment}, stream)
    loader = (
        'import json,os,sys; p=sys.argv[1]; '
        'd=json.load(open(p)); os.unlink(p); os.execve(d["argv"][0],d["argv"],d["env"])'
    )
    try:
        tmux('respawn-pane', '-k', '-t', pane, '-c', str(live),
             shlex.join([python, '-c', loader, str(launch)]))
        for _ in range(24):
            time.sleep(.5)
            try:
                request('/api/healthz')
                schema = request('/openapi.json')['components']['schemas']['BuildRequest']['properties']
                if ('vectors_only' in schema) == expect_vectors_only:
                    return True
            except (OSError, KeyError, ValueError):
                continue
        return False
    finally:
        launch.unlink(missing_ok=True)


if digest(archive) != SHA:
    raise ValueError('archive_changed')
for name in modules:
    if digest(live / relative / name) != BASELINE[name]:
        raise ValueError('live_baseline_changed')
    if digest(stage / relative / name) != CANDIDATE[name]:
        raise ValueError('staged_file_changed')
sys.path.insert(0, str(live / 'src'))
from clinical_matcher.config import Settings
settings = Settings.load(live)
request('/api/healthz')
if 'vectors_only' in request('/openapi.json')['components']['schemas']['BuildRequest']['properties']:
    raise ValueError('already_running_candidate')
pane, pid = tmux('display-message', '-p', '-t', target, '#{pane_id} #{pane_pid}').split()
proc = Path('/proc') / pid
argv = [os.fsdecode(value) for value in (proc / 'cmdline').read_bytes().split(b'\0') if value]
if argv[0] != python or (proc / 'cwd').resolve() != live:
    raise ValueError('unexpected_runtime')
environment = dict(os.fsdecode(value).split('=', 1) for value in
                   (proc / 'environ').read_bytes().split(b'\0') if b'=' in value)
environment = {key: value for key, value in environment.items()
               if not key.lower().endswith('_proxy')}
backup = root / ('before-vector-release-' + SHA[:16])
backup.mkdir(mode=0o700, exist_ok=False)
for name in modules:
    shutil.copy2(live / relative / name, backup / name)

ensure_idle()
try:
    install(stage / relative)
    if not restart(True):
        raise RuntimeError('candidate_health_or_schema_failed')
except Exception as exc:
    install(backup)
    restored = restart(False)
    print(json.dumps({'status': 'ROLLED_BACK' if restored else 'ROLLBACK_HEALTH_FAILED',
                      'failure': type(exc).__name__, 'backup': str(backup)}))
else:
    print(json.dumps({'status': 'DEPLOYED', 'backup': str(backup),
                      'candidate': str(stage), 'modules': CANDIDATE,
                      'health': 'OK', 'vectors_only_schema': True}))
