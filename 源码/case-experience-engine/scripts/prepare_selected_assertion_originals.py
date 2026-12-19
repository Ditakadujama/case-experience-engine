"""Add comparison-time context to frozen originals for the preselected 50 claims."""
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,EXPERIENCE_STAGE+'/src')
from case_experience.source_review import assertion_time_context

root=Path(__file__).resolve().parent
os.umask(0o077)
base=Path('/data/.ce-remediation-20261111')
selection=base/'assertion-source-audit50-v1'
manifest=json.loads((selection/'summary.json').read_text())
assert manifest['status']=='FINISHED' and manifest['selected_assertions']==50
selected_path=selection/'selected.private.json'
assert hashlib.sha256(selected_path.read_bytes()).hexdigest()==manifest['selection_sha256']
selected=json.loads(selected_path.read_text())
prepared={}
for group,folder in [('checkpoint_original','validated-checkpoint-original-review-v2'),
                     ('checkpoint_coverage','validated-checkpoint-original-review-v2'),
                     ('standalone_slice','comparable-slice-original-preparation-v1')]:
    index={}
    for path in (base/folder).glob('U*.private.json'):
        record=json.loads(path.read_text())
        key=(record['trace'],record['unit_id'],record['claim_sha256'])
        assert key not in index
        index[key]=(path,record)
    prepared[group]=index
provenance=[]
for index,row in enumerate(selected,1):
    unit=row['unit']
    digest=hashlib.sha256(unit['text'].encode()).hexdigest()
    key=(row['preparation_trace'],unit['id'],digest)
    source,old=prepared[row['group']][key]
    assert old['request']['original_documents']
    context=assertion_time_context(unit)
    private={**old,'trace':row['sample'],'request':{**old['request'],'source_context':context},
             'result':{'sample':index,'status':'SOURCE_PREPARED_WITH_TIME_CONTEXT'},
             'selection_signature':row['assertion_signature'],
             'parent_preparation_file':str(source),
             'parent_preparation_sha256':hashlib.sha256(source.read_bytes()).hexdigest()}
    private['parent_request_sha256']=old['request_sha256']
    private['request_sha256']=hashlib.sha256(json.dumps(private['request'],ensure_ascii=False).encode()).hexdigest()
    assert private['request']['original_documents']==old['request']['original_documents']
    path=root/f'U{index:03d}.private.json'
    with path.open('x') as stream:json.dump(private,stream,ensure_ascii=False,indent=2)
    provenance.append({'sample':row['sample'],'prepared_file':path.name,
                       'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                       'parent_preparation_sha256':private['parent_preparation_sha256']})
(root/'source_proof.private.json').write_text(json.dumps(provenance,indent=2))
summary={'status':'FINISHED','prepared_assertions':len(provenance),
         'selection_sha256':manifest['selection_sha256'],'source_context_attached':True,
         'original_document_bodies_unchanged':True,'new_database_source_reads':False,
         'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
         'scope':'same frozen originals with explicit case anchor and cited event dates; no support verdict assigned'}
(root/'summary.json').write_text(json.dumps(summary,indent=2))
print(json.dumps(summary),flush=True)
