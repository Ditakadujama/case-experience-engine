"""Exercise preview against real operational logs, without applying deletion."""
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess

from dotenv import dotenv_values

project=Path('/data/case-experience-engine')
config=dotenv_values(project/'.env')
runs=(project/(config.get('CE_RUNS_DIR') or 'runs')).resolve()
assert runs.is_dir() and runs.is_relative_to(project)
output=Path('/data/.ce-remediation-20261111/retention-preview-v1')
output.mkdir(mode=0o700)


def fingerprint():
    entries={}
    for path in sorted(runs.rglob('*')):
        if path.is_symlink():
            entries[str(path.relative_to(runs))]={'symlink':os.readlink(path)}
        elif path.is_file():
            info=path.stat()
            entries[str(path.relative_to(runs))]={'mode':stat.S_IMODE(info.st_mode),
                'mtime_ns':info.st_mtime_ns,'size':info.st_size,
                'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
    return hashlib.sha256(json.dumps(entries,sort_keys=True).encode()).hexdigest(),len(entries)


before,count=fingerprint()
cutoff=datetime.now(timezone.utc).replace(microsecond=0).isoformat()
plan=output/'plan.private.json'
env={key:value for key,value in os.environ.items() if not key.lower().endswith('_proxy')}
env['PYTHONPATH']=STAGE+'/src'
command=['/data/case-experience-engine/.venv/bin/python','-m','case_experience.cli',
         'trace-retention','--before',cutoff,'--output',str(plan)]
assert '--apply-plan' not in command
result=subprocess.run(command,cwd=project,env=env,text=True,capture_output=True,timeout=60)
if result.returncode:
    print(json.dumps({'status':'FAILED','exit_code':result.returncode}))
else:
    report=json.loads(result.stdout)
    after,count_after=fingerprint()
    assert report['mode']=='PREVIEW_ONLY'
    assert before==after and count==count_after
    assert stat.S_IMODE(plan.stat().st_mode)==0o600
    report.update(status='VERIFIED',operational_files_checked=count,
        filesystem_fingerprint_before=before,filesystem_fingerprint_after=after,
        operational_logs_unchanged=True,source_database_operations=False,
        deletion_applied=False,automatic_retention_policy_configured=False,
        cutoff_origin='observation time for read-only preview exercise, not an approved retention policy',
        candidate_stage=STAGE,plan_sha256=hashlib.sha256(plan.read_bytes()).hexdigest())
    (output/'summary.json').write_text(json.dumps(report,indent=2))
    print(json.dumps(report))
