"""Upload a source-only immutable candidate and verify it without switching services."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tarfile
from tempfile import TemporaryDirectory

from direct_server_check import execute, upload_file

REMOTE_VERIFY = '''
from pathlib import Path
import hashlib,json,os,subprocess,tarfile
from dotenv import dotenv_values
archive=Path(ARCHIVE);stage=Path(STAGE)
assert hashlib.sha256(archive.read_bytes()).hexdigest()==SHA
stage.mkdir(mode=0o700,exist_ok=False)
with tarfile.open(archive) as package:
    for member in package.getmembers():
        assert member.isfile() and not member.name.startswith('/') and '..' not in Path(member.name).parts
        assert member.name.split('/')[0] in ('src','scripts','tests') or member.name in (
            'pyproject.toml','requirements.lock','run_pipeline.py','start.sh')
    package.extractall(stage,filter='data')
source_count=0
for path in stage.rglob('*.py'):
    compile(path.read_bytes(),str(path),'exec');source_count+=1
env={key:value for key,value in os.environ.items() if not key.lower().endswith('_proxy')}
env={**{key:value for key,value in dotenv_values(Path(REMOTE_PROJECT)/'.env').items()
         if value is not None and not key.lower().endswith('_proxy')},**env}
env['PYTHONPATH']=str(stage/'src')+':/data/clinical-trajectory-matcher/src:/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages'
command=[str(Path(REMOTE_PROJECT)/'.venv/bin/python'),'-m','pytest','-q','-c',str(stage/'pyproject.toml'),str(stage/'tests')]
result=subprocess.run(command,cwd=stage,env=env,text=True,capture_output=True,timeout=90)
log=stage/'tests.log';log.write_text(result.stdout+result.stderr);log.chmod(0o600)
output={'stage':str(stage),'sha256':SHA,'source_files_compiled':source_count,
    'test_returncode':result.returncode,'summary':result.stdout.splitlines()[-1:],
    'service_switched':False,'tests_log_sha256':hashlib.sha256(log.read_bytes()).hexdigest()}
(stage/'verification.json').write_text(json.dumps(output,indent=2))
print(json.dumps(output))
'''


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--remote-root',default='/data/.ce-remediation-20261111')
    parser.add_argument('--project-root',type=Path,default=Path(__file__).resolve().parents[1])
    parser.add_argument('--remote-project',default='/data/case-experience-engine')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    root=args.project_root.resolve()
    with TemporaryDirectory(prefix='ce-source-stage-') as temporary:
        archive=Path(temporary)/'source.tar.gz'
        with tarfile.open(archive,'w:gz') as package:
            for folder in ('src','scripts','tests'):
                for path in sorted((root/folder).rglob('*')):
                    if path.is_file() and '__pycache__' not in path.parts and path.suffix!='.pyc':
                        package.add(path,arcname=path.relative_to(root).as_posix(),recursive=False)
            for name in ('pyproject.toml','requirements.lock','run_pipeline.py','start.sh'):
                path=root/name
                if path.is_file():package.add(path,arcname=name,recursive=False)
        sha=hashlib.sha256(archive.read_bytes()).hexdigest()
        remote=str(Path(args.remote_root)/('candidate-'+sha+'.tar.gz'))
        stage=str(Path(args.remote_root)/('candidate-'+sha[:12]))
        upload_file(archive,remote)
        header='ARCHIVE='+repr(remote)+'\nSHA='+repr(sha)+'\nSTAGE='+repr(stage)+'\nREMOTE_PROJECT='+repr(args.remote_project)+'\n'
        result=json.loads(execute(header+REMOTE_VERIFY,130))
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result))
    return int(result['test_returncode']!=0)


if __name__=='__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print('Candidate verification failed: '+type(exc).__name__,file=sys.stderr)
        raise SystemExit(1) from None
