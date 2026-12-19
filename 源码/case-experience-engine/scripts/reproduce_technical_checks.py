"""Reproduce implemented technical checks and record exact source fingerprints.

This runner identifies unverified requirements explicitly. It does not grant
clinical acceptance from unit tests or substitute for the complete task book.
"""
import argparse
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter


def fingerprint(root):
    entries={}
    for folder in ('src','tests','scripts'):
        for path in sorted((root/folder).rglob('*')):
            if path.is_file() and path.suffix in ('.py','.txt','.html','.js','.css','.svg'):
                entries[str(path.relative_to(root))]=hashlib.sha256(path.read_bytes()).hexdigest()
    for filename in ('run_pipeline.py','start.sh','pyproject.toml','requirements.lock'):
        path=root/filename
        if path.is_file():entries[filename]=hashlib.sha256(path.read_bytes()).hexdigest()
    return {'files':entries,'tree_sha256':hashlib.sha256(json.dumps(entries,sort_keys=True).encode()).hexdigest()}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--server',action='store_true',help='Include authorized direct read-only server checks')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    root=Path(__file__).resolve().parents[1]
    matcher=root.parent/'clinical-trajectory-matcher'
    args.output.mkdir(parents=True,mode=0o700,exist_ok=False)
    os.umask(0o077)
    env={key:value for key,value in os.environ.items() if not key.lower().endswith('_proxy')}
    manifest={'started_utc':datetime.now(timezone.utc).isoformat(),
        'source':{root.name:fingerprint(root),matcher.name:fingerprint(matcher)},
        'steps':[],'acceptance':'INCOMPLETE',
        'paused_by_user':['knowledge-base integration and full five-layer tracing'],
        'excluded_by_user':['physician blind review, physician materials and acceptance signatures'],
        'unverified_requirements':[
            '50 experience claims linked to original clinical records',
            '20 real treatment decision points',
            'successful full real case enhancement and its clinical applicability',
            'retrieval ablation and fixed real query cohort comparison',
            'original timestamp availability and ICU admission identity',
            'account roles, unauthorized account isolation, retention and log encryption',
            'case-enhanced concurrency and end-to-end clinical acceptance']}
    commands=[
        ('static_compile',root,[str(root/'.venv/bin/python'),str(root/'scripts/compile_source_tree.py'),str(root),str(matcher)],30),
        ('experience_tests',root,[str(root/'.venv/bin/python'),'-m','pytest','-q'],90),
        ('matcher_tests',matcher,[str(matcher/'.venv/bin/python'),'-m','pytest','-q'],90)]
    if args.server:
        for script in ('audit_source_projection_coverage.py','audit_active_vectors.py',
                       'audit_real_summary_dates.py','audit_real_treatment_actions.py',
                       'audit_real_anchor_availability.py','audit_service_access.py','audit_identity_schema.py'):
            commands.append((Path(script).stem,root,[str(root/'.venv/bin/python'),
                str(root/'scripts/direct_server_check.py'),str(root/'scripts'/script),'--timeout','110'],140))
    for name,cwd,command,timeout in commands:
        start=perf_counter()
        result=subprocess.run(command,cwd=cwd,env=env,capture_output=True,text=True,timeout=timeout)
        log=args.output/(name+'.log')
        log.write_text(result.stdout+result.stderr)
        passed=result.returncode==0
        if name.startswith('audit_') and passed:
            try:
                data=json.loads(result.stdout)
                passed=not data.get('error_type') and data.get('status') not in ('FAILED','UNAVAILABLE')
            except ValueError:
                passed=False
        manifest['steps'].append({'name':name,'executed':True,'exit_code':result.returncode,
            'technical_execution_passed':passed,'duration_seconds':round(perf_counter()-start,3),
            'log':log.name,'log_sha256':hashlib.sha256(log.read_bytes()).hexdigest()})
        (args.output/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps({'step':name,'technical_execution_passed':passed}),flush=True)
    manifest['finished_utc']=datetime.now(timezone.utc).isoformat()
    manifest['final_source']={root.name:fingerprint(root),matcher.name:fingerprint(matcher)}
    manifest['source_unchanged']=all(manifest['source'][name]['tree_sha256']==value['tree_sha256']
        for name,value in manifest['final_source'].items())
    manifest['technical_execution_passed']=manifest['source_unchanged'] and all(
        step['technical_execution_passed'] for step in manifest['steps'])
    (args.output/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
    return 0 if manifest['technical_execution_passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
