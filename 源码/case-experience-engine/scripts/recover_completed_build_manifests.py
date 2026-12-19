"""Index completed build responses using their recorded configuration and code.

Recovery never changes original responses, checkpoints, or existing manifests.
Dependency versions are observed at recovery, not attested at execution time.
"""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

root = Path(REPLAY_ROOT)
protocol = json.loads((root/'protocol.json').read_text())
source = Path(protocol['candidate_stage'])
assert json.loads((source/'verification.json').read_text())['test_returncode'] == 0
sys.path.insert(0, str(source/'src'))
from case_experience.run_manifest import export_run_manifest, write_private


class RecordedConfiguration:
    def __init__(self, value):
        self.value = value

    def public(self):
        return self.value


counts = Counter()
for checkpoint in sorted(root.glob('D*.result.json')):
    sample = json.loads(checkpoint.read_text())['sample']
    traces = [path for path in (root/'traces').glob(sample+'_*')
              if (path/'response.json').is_file()]
    if len(traces) != 1:
        counts['missing_or_ambiguous_response'] += 1
        continue
    trace = traces[0]
    if (trace/'run_manifest.json').exists():
        counts['existing_manifest_retained'] += 1
        continue
    recorded = json.loads((trace/'manifest.json').read_text())['configuration']
    assert recorded['prompt_version'] == protocol['model_prompt_version']
    write_private(trace/'manifest_recovery.json', {
        'recovered_at': datetime.now(timezone.utc).isoformat(),
        'source_archive_sha256': json.loads((source/'verification.json').read_text())['sha256'],
        'configuration_source': 'manifest.json recorded by the original trace',
        'dependency_versions_observed_at': 'recovery; original execution versions not independently attested',
        'reason': 'runner bookkeeping failure after the original API response was saved'})
    export_run_manifest(trace, RecordedConfiguration(recorded), source_root=source)
    counts['recovered_manifests'] += 1
print(json.dumps({'counts':dict(counts), 'scope':'completed build evidence indexing only; no changed results or acceptance claim'}))
