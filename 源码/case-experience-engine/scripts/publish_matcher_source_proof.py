"""Publish the tested source-proof contract when the matcher has no active jobs."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import time

import pymysql

live=Path('/data/clinical-trajectory-matcher')
stage=Path(STAGE)
base=Path('/data/.ce-remediation-20261111')
sys.path.insert(0,str(stage/'src'))
from clinical_matcher.config import Settings
settings=Settings.load(live)


def main():
    archive=base/('candidate-'+SHA+'.tar.gz')
    assert hashlib.sha256(archive.read_bytes()).hexdigest()==SHA
    verified=json.loads((stage/'verification.json').read_text())
    assert verified['test_returncode']==0 and verified['sha256']==SHA
    relative=Path('src/clinical_matcher/experience_recall.py')
    assert (live/relative).read_bytes()==(Path(BASELINE_STAGE)/relative).read_bytes()
    for source in (stage/'src/clinical_matcher').rglob('*.py'):
        if source.name!='experience_recall.py' and '__pycache__' not in source.parts:
            assert source.read_bytes()==(live/source.relative_to(stage)).read_bytes()
    with tarfile.open(archive) as package:
        assert package.extractfile(relative.as_posix()).read()==(stage/relative).read_bytes()
    with pymysql.connect(host=settings.state_db_host,port=settings.state_db_port,
            user=settings.state_db_user,password=settings.state_db_password,database=settings.state_db_name,
            connect_timeout=8,read_timeout=15) as db,db.cursor() as cursor:
        cursor.execute('START TRANSACTION READ ONLY')
        cursor.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')")
        busy=cursor.fetchone()[0]
        db.rollback()
    if busy:return {'status':'DEFERRED_ACTIVE_JOBS','count':busy}
    directory=base/'matcher-proof2-cutover';directory.mkdir(mode=0o700,exist_ok=False)
    shutil.copy2(live/relative,directory/'experience_recall.before.py')
    subprocess.run(['tmux','send-keys','-t','clinical-trajectory-matcher','C-c'],check=True,timeout=8)
    stopped=False
    for _ in range(40):
        with socket.socket() as client:
            client.settimeout(1);listening=client.connect_ex(('127.0.0.1',8765))==0
        session=subprocess.run(['tmux','has-session','-t','clinical-trajectory-matcher'],capture_output=True,timeout=5)
        if not listening and session.returncode!=0:stopped=True;break
        time.sleep(.5)
    if not stopped:return {'status':'STOP_UNCONFIRMED'}
    temporary=(live/relative).with_suffix('.proof-tmp')
    shutil.copy2(stage/relative,temporary);os.replace(temporary,live/relative)
    result={'status':'INSTALLED_SERVICE_STOPPED','candidate':STAGE,'archive_sha256':SHA,
        'installed_sha256':hashlib.sha256((live/relative).read_bytes()).hexdigest()}
    (directory/'release.json').write_text(json.dumps(result,indent=2))
    return result


print(json.dumps(main()))
