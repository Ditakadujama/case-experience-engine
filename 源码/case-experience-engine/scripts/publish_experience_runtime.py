"""Switch to a verified immutable experience package, with automatic rollback."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tarfile
import time
from urllib.request import build_opener,ProxyHandler,Request

from dotenv import dotenv_values

live=Path('/data/case-experience-engine')
stage=Path(STAGE)
base=Path('/data/.ce-remediation-20261111')
archive=base/('candidate-'+SHA+'.tar.gz')
opener=build_opener(ProxyHandler({}))
python=str(live/'.venv/bin/python')
target='case-experience-engine'


def tmux(*args):
    return subprocess.check_output(['tmux',*args],text=True,timeout=8).strip()


def get(path,timeout=4):
    with opener.open('http://127.0.0.1:8776'+path,timeout=timeout) as response:
        return json.load(response)


def runtime_environment():
    pid=tmux('display-message','-p','-t',target,'#{pane_pid}')
    return dict(os.fsdecode(value).split('=',1) for value in
        (Path('/proc')/pid/'environ').read_bytes().split(b'\0') if b'=' in value)


def main():
    assert hashlib.sha256(archive.read_bytes()).hexdigest()==SHA
    verified=json.loads((stage/'verification.json').read_text())
    assert verified['test_returncode']==0 and verified['sha256']==SHA
    with tarfile.open(archive) as package:
        names={member.name for member in package.getmembers() if member.isfile() and member.name.startswith('src/')}
        assert names=={path.relative_to(stage).as_posix() for path in (stage/'src').rglob('*')
            if path.is_file() and '__pycache__' not in path.parts}
        for name in names:
            assert package.extractfile(name).read()==(stage/name).read_bytes()
    health=get('/healthz')
    assert health['mode']=='live' and health['source_kind']=='icu_summary'
    pane,pid=tmux('display-message','-p','-t',target,'#{pane_id} #{pane_pid}').split()
    proc=Path('/proc')/pid
    argv=[os.fsdecode(value) for value in (proc/'cmdline').read_bytes().split(b'\0') if value]
    assert argv[0]==python and (proc/'cwd').resolve()==live
    original={key:value for key,value in runtime_environment().items() if not key.lower().endswith('_proxy')}
    previous_path=original.get('PYTHONPATH','').split(os.pathsep)[0]
    assert previous_path and previous_path!=str(stage/'src')
    config={**dotenv_values(live/'.env'),**original}
    runs=Path(config.get('CE_RUNS_DIR') or 'runs')
    if not runs.is_absolute():runs=live/runs
    now=time.time();unfinished=[]
    for trace in runs.iterdir() if runs.exists() else []:
        if not trace.is_dir() or now-trace.stat().st_mtime>=600:continue
        if (trace/'answer_response.json').exists() or (trace/'cross_check_response.json').exists():continue
        if (trace/'10_final_input.json').exists() or ((trace/'manifest.json').exists() and not (trace/'response.json').exists()):
            unfinished.append(trace)
    if unfinished:return {'status':'DEFERRED_ACTIVE_REQUESTS','count':len(unfinished)}
    directory=base/('experience-cutover-'+SHA[:12]);directory.mkdir(mode=0o700,exist_ok=False)

    def restart(environment,expected_path):
        launch=directory/'launch.private.json'
        fd=os.open(launch,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as stream:json.dump({'argv':argv,'env':environment},stream)
        loader='import json,os,sys; p=sys.argv[1]; d=json.load(open(p)); os.unlink(p); os.execve(d["argv"][0],d["argv"],d["env"])'
        try:
            tmux('respawn-pane','-k','-t',pane,'-c',str(live),shlex.join([python,'-c',loader,str(launch)]))
            for _ in range(32):
                time.sleep(.5)
                try:
                    if get('/healthz')['ok'] and runtime_environment().get('PYTHONPATH','').split(os.pathsep)[0]==expected_path:
                        return True
                except (OSError,ValueError,KeyError,subprocess.SubprocessError):pass
            return False
        finally:launch.unlink(missing_ok=True)

    candidate=original|{'PYTHONPATH':str(stage/'src')+(os.pathsep+original['PYTHONPATH'] if original.get('PYTHONPATH') else '')}
    try:
        assert restart(candidate,str(stage/'src'))
        status=get('/case-experience/v1/status',timeout=30)
        assert status['configuration']['prompt_version']=='1.7.0'
        get('/case-experience/v1/source/profile',timeout=20)
        get('/case-experience/v1/matcher/health',timeout=30)
        body={'query_patient_id':'SYNTHETIC_RELEASE_PROBE','query_anchor_time':'2026-01-01T08:00:00+08:00',
            'doctor_question':'工程边界检查','current_patient_key_context':{'patient_summary':'合成检查'},'analysis_scope':'strict_historical'}
        with opener.open(Request('http://127.0.0.1:8776/case-experience/v1/build',json.dumps(body).encode(),
                {'Content-Type':'application/json'}),timeout=8) as response:strict=json.load(response)
        assert strict['status']=='FAILED' and '累计摘要不能' in strict['reason']
    except Exception as exc:
        restored=restart(original,previous_path)
        result={'status':'ROLLED_BACK' if restored else 'ROLLBACK_UNCONFIRMED','type':type(exc).__name__}
    else:
        result={'status':'DEPLOYED','candidate':str(stage),'archive_sha256':SHA,'prompt_version':'1.7.0',
            'source_profile':'OK','matcher_health':'OK','strict_summary_rejected':True,'previous_runtime':previous_path}
    (directory/'release.json').write_text(json.dumps(result,indent=2))
    return result


print(json.dumps(main()))
