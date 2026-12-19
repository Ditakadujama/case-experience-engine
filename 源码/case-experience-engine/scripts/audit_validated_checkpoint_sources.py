"""Audit real validated aggregation checkpoints without claiming a fresh end-to-end run.

Runs on the private server. Copies frozen inputs into an explicitly labelled audit
view; original traces remain unchanged. Only aggregate counts leave the server.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil

root=Path(__file__).resolve().parent
os.umask(0o077)
base=Path('/data/.ce-remediation-20261111')
specifications=[
    ('original',base/'saved-aggregation-contract-v1',
     base/'frozen-cohort-replay-v6/traces','FROZEN_V6_Q031_*'),
    ('coverage',base/'saved-aggregation-coverage-v1',
     base/'q031-complete-candidate-v1/traces','Q031_COMPLETE_CANDIDATE_*'),
]
view=root/'audit-view'
(view/'traces').mkdir(parents=True,mode=0o700,exist_ok=False)
for label,checkpoint,originals,pattern in specifications:
    summary=json.loads((checkpoint/'summary.json').read_text())
    assert summary['status']=='FINISHED' and summary['bundle_guard_passed'] is True
    checked=[path for path in (checkpoint/'traces').iterdir()
             if path.is_dir() and (path/'validated_bundle.json').is_file()]
    originals=[path for path in originals.glob(pattern) if path.is_dir()]
    assert len(checked)==len(originals)==1
    sources={'08_case_experience_bundle.json':checked[0]/'validated_bundle.json',
             'raw_timelines.json':originals[0]/'raw_timelines.json'}
    bundle=json.loads(sources['08_case_experience_bundle.json'].read_text())
    timelines=json.loads(sources['raw_timelines.json'].read_text())
    assert {unit['case_id'] for unit in bundle['case_evidence_units']} <= {
        row['case_id'] for row in timelines}
    destination=view/'traces'/label
    destination.mkdir(mode=0o700)
    for filename,source in sources.items():
        shutil.copyfile(source,destination/filename)
        (destination/filename).chmod(0o600)
    (destination/'audit_origin.json').write_text(json.dumps({
        'scope':'validated aggregation checkpoint; not a fresh end-to-end answer',
        'sources':{name:{'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
                   for name,path in sources.items()}},indent=2))

audit=Path(AUDITOR).read_text().replace("'answer_response.json'","'audit_origin.json'")
namespace={'REPLAY_ROOT':str(view)}
exec(compile(audit,str(AUDITOR),'exec'),namespace)
result={**namespace['result'],'status':'FINISHED',
        'scope':'two validated aggregation checkpoints; literal source support only; not fresh end-to-end success'}
(root/'summary.json').write_text(json.dumps(result,indent=2))
