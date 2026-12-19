"""Publish verified source modules and start the journaled v2-to-v3 migration.

Requires an idle matcher. The service remains stopped until separate verification
and recovery; immutable source versions and exact rollback pointers are retained.
"""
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
archive=base/('candidate-'+SHA+'.tar.gz')
modules=('store.py','engine.py','experience_recall.py','broad_experience_recall.py','summary.py','reuse.py')
sys.path.insert(0,str(stage/'src'))
from clinical_matcher.config import Settings
settings=Settings.load(live)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    assert digest(archive)==SHA
    assert '307 passed' in (stage/'tests.log').read_text().splitlines()[-1]
    assert "PARSER_VERSION = 'summary-projection-3'" in (stage/'src/clinical_matcher/summary.py').read_text()
    assert "PARSER_VERSION = 'summary-projection-2'" in (live/'src/clinical_matcher/summary.py').read_text()
    for name in ('config.py','models.py','extract.py','vectors.py','retrieval.py'):
        assert digest(live/'src/clinical_matcher'/name)==digest(stage/'src/clinical_matcher'/name),name
    with tarfile.open(archive) as package:
        for name in modules:
            relative='src/clinical_matcher/'+name
            assert package.extractfile(relative).read()==(stage/relative).read_bytes()
    with pymysql.connect(host=settings.state_db_host,port=settings.state_db_port,
            user=settings.state_db_user,password=settings.state_db_password,database=settings.state_db_name,
            connect_timeout=8,read_timeout=15) as db,db.cursor() as cursor:
        cursor.execute('START TRANSACTION READ ONLY')
        cursor.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')")
        busy=cursor.fetchone()[0]
        db.rollback()
    if busy:
        return {'status':'DEFERRED_ACTIVE_JOBS','count':busy,'source_changed':False}
    root=base/'projection-v3-cutover'
    root.mkdir(mode=0o700,exist_ok=False)
    backup=root/'source-before';backup.mkdir(mode=0o700)
    before={name:digest(live/'src/clinical_matcher'/name) for name in modules}
    for name in modules:shutil.copy2(live/'src/clinical_matcher'/name,backup/name)
    state={'status':'PREPARED','candidate':str(stage),'candidate_sha256':SHA,
        'baseline_source':before,'source_backup':str(backup)}
    state_file=root/'cutover.json'
    state_file.write_text(json.dumps(state,indent=2));state_file.chmod(0o600)
    # No production jobs are active; gracefully close only this tmux service.
    subprocess.run(['tmux','send-keys','-t','clinical-trajectory-matcher','C-c'],check=True,timeout=8)
    stopped=False
    for _ in range(40):
        with socket.socket() as client:
            client.settimeout(1);listening=client.connect_ex(('127.0.0.1',8765))==0
        session=subprocess.run(['tmux','has-session','-t','clinical-trajectory-matcher'],capture_output=True,timeout=5)
        if not listening and session.returncode!=0:
            stopped=True;break
        time.sleep(.5)
    if not stopped:
        state['status']='STOP_UNCONFIRMED';state_file.write_text(json.dumps(state,indent=2))
        return state
    for name in modules:
        destination=live/'src/clinical_matcher'/name
        assert digest(destination)==before[name]
        temporary=destination.with_suffix('.projection3-tmp')
        shutil.copy2(stage/'src/clinical_matcher'/name,temporary)
        os.replace(temporary,destination)
    state.update(status='SOURCE_INSTALLED_SERVICE_STOPPED',
        installed_source={name:digest(live/'src/clinical_matcher'/name) for name in modules})
    state_file.write_text(json.dumps(state,indent=2))
    header='STAGE='+repr(str(stage))+'\nTARGET_VERSION='+repr('summary-projection-3')+'\nPREVIOUS_VERSION='+repr('summary-projection-2')+'\nJOURNAL_ROOT='+repr(str(root))+'\nMAX_GROUPS=100000\nCHANGED_ONLY=False\n'
    run=root/'run.py';run.write_text(header+MIGRATION);run.chmod(0o600)
    env={key:value for key,value in os.environ.items() if not key.lower().endswith('_proxy')}
    with (root/'run.private.log').open('x') as log:
        os.chmod(log.name,0o600)
        process=subprocess.Popen([str(live/'.venv/bin/python'),str(run)],cwd=root,env=env,
            stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    (root/'pid').write_text(str(process.pid))
    state.update(status='MIGRATING',pid=process.pid,service_stopped=True)
    state_file.write_text(json.dumps(state,indent=2))
    return state


print(json.dumps(main()))
