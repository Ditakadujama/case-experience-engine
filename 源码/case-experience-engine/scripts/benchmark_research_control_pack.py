"""Check exact restoration and serialized sizes of the saved real controls."""
import hashlib
import json
from pathlib import Path
import sys

root=Path(ROOT)
sys.path.insert(0,str(root))
from research_pack import pack_records,unpack_records,FORMAT

parent=Path('/data/.ce-remediation-20261111/live-research-controls-v1')
summary=json.loads((parent/'summary.json').read_text())
source=parent/'traces'/summary['trace_id']/'research_control_records.json'
records=json.loads(source.read_text())
base=json.loads((parent/'A_input.private.json').read_text())
original=next(Path('/data/.ce-remediation-20261111/targeted-candidate-replay-v9/traces').glob('FROZEN_V9_Q031_*'))
fixed=json.loads((original/'fixed_knowledge_status.json').read_text())
base.update(FIXED_KNOWLEDGE_STATUS=fixed.get('status'),FIXED_KNOWLEDGE_SOURCES=fixed.get('sources',[]),
            FIXED_KNOWLEDGE_LIMITATIONS=fixed.get('limitations',[]))
rows={'B':records,'D':[{key:value for key,value in record.items() if key!='future'} for record in records],
      'E':json.loads((parent/'E_input.private.json').read_text())['CASE_EXPERIENCE']['historical_cases']}
out={}
for arm,source_records in rows.items():
    packet=pack_records(source_records)
    assert unpack_records(json.loads(json.dumps(packet,ensure_ascii=False)))==source_records
    payload={**base,'CASE_EXPERIENCE':{'record_pack':packet}}
    out[arm]={'default_chars':len(json.dumps(payload,ensure_ascii=False,default=str)),
              'compact_chars':len(json.dumps(payload,ensure_ascii=False,default=str,separators=(',',':'))),
              'roundtrip_exact':True}
report={'records':len(records),'past_events':sum(len(record['past']) for record in records),
        'future_events':sum(len(record['future']) for record in records),'format':FORMAT,'sizes':out,
        'source_records_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
        'codec_sha256':hashlib.sha256((root/'research_pack.py').read_bytes()).hexdigest(),
        'scope':'lossless structural compression; no case or event selection and no model calls'}
(root/'summary.json').write_text(json.dumps(report,indent=2))
print(json.dumps(report))
