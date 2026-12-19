"""Index evidence only for replay requests with a committed result."""
from collections import Counter
import json
from pathlib import Path
import re
import sys

root = Path(REPLAY_ROOT)
source = Path(EXPERIENCE_STAGE)
revision = re.search(r'-v(\d+)$', root.name)[1]
verification = json.loads((source/'verification.json').read_text())
assert verification['test_returncode'] == 0
sys.path.insert(0,str(source/'src'))
from case_experience.run_manifest import export_run_manifest

class RecordedConfiguration:
    def __init__(self, value):
        self.value = value

    def public(self):
        return self.value

counts = Counter()
checkpoint_states = Counter()
for path in sorted(root.glob('Q*.result.json')):
    result = json.loads(path.read_text())
    traces = list((root/'traces').glob(f'FROZEN_V{revision}_{result["sample"]}_*'))
    if len(traces) != 1:
        counts['missing_or_ambiguous_trace'] += 1
        continue
    trace = traces[0]
    if not (trace/'answer_response.json').is_file():
        counts['missing_final_response'] += 1
        continue
    configuration = json.loads((trace/'manifest.json').read_text())['configuration']
    manifest = export_run_manifest(trace,RecordedConfiguration(configuration),source_root=source)
    counts['indexed_traces'] += 1
    checkpoint_states.update(row['status'] for row in manifest['checkpoints'])
print(json.dumps({'counts':dict(counts),'checkpoint_states':dict(checkpoint_states),
    'experience_stage_archive_sha256':verification['sha256'],
    'scope':'private per-run evidence indexes; no acceptance claim'},indent=2))
