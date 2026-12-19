"""Re-extract a fixed set of saved inputs with the corrected time precision prompt."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, STAGE + '/src')
import httpx
from case_experience import provider
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.engine import SLICE_GOALS, validate_slice
from case_experience.models import SliceBatch


def read(path):
    return json.loads(path.read_bytes())


async def main():
    os.umask(0o077)
    os.chdir('/data/case-experience-engine')
    root = Path(__file__).resolve().parent
    candidates = []
    seen = set()
    for path in sorted((root.parent / 'all-retained-slice-extraction-v1/traces').glob('*/model_evidence_*.json')):
        record = read(path)
        if record.get('status') != 'validated' or 'messages' not in record:
            continue
        wire = record['messages'][1]['content']
        digest = hashlib.sha256(wire.encode()).hexdigest()
        if digest not in seen:
            candidates.append((path, record, digest))
            seen.add(digest)
    selected = candidates[1:6]
    assert len(selected) == 5
    protocol = {'selection': 'saved validated calls in path order, positions 2 through 6',
                'source_sha256': {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                                  for path, _, _ in selected},
                'prompt_sha256': hashlib.sha256((root / 'prompts/evidence.txt').read_bytes()).hexdigest(),
                'evidence_output_tokens': 10000}
    (root / 'protocol.json').write_text(json.dumps(protocol, indent=2) + '\n')
    provider.PROMPT_ROOT = root / 'prompts'
    settings = Settings.load().model_copy(update={'runs_dir': root / 'traces', 'concurrency': 1,
                                                 'evidence_output_tokens': 10000, 'max_output_tokens': 10000})
    results = []
    async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
        models = provider.Models(settings, client)
        for index, (path, old, digest) in enumerate(selected, 1):
            payload = json.loads(old['messages'][1]['content'])
            assert payload['ANALYSIS_SCOPE'] == 'retrospective_summary'
            trace = Trace(settings.runs_dir, f'TIME_PRECISION_{index:03d}', settings)
            row = {'sample': index, 'input_sha256': digest}
            try:
                async with asyncio.timeout(130):
                    output = await models.call('evidence', payload, SliceBatch, trace)
                cases = {case['case_id']: case for case in payload['cases']}
                assert {item.case_id for item in output.cases} == set(cases)
                for item in output.cases:
                    validate_slice(item, cases[item.case_id], set(payload['plan']['case_goals']))
                saved, = [read(file) for file in trace.path.glob('model_evidence_*.json')]
                assert saved['messages'][1]['content'] == old['messages'][1]['content']
                claims = [claim.text for item in output.cases for field in SLICE_GOALS
                          for claim in getattr(item, field)]
                row.update(status='VALIDATED', claims=len(claims),
                           hour_mentions=sum(bool(re.search(r'小时|[0-9]+[hH]', text)) for text in claims),
                           day_mentions=sum(bool(re.search(r'第.*天|[0-9]+天', text)) for text in claims))
            except Exception as exc:
                row.update(status='FAILED', error_type=type(exc).__name__)
            trace.save('precision_result', row)
            results.append(row)
            (root / f'S{index:03d}.json').write_text(json.dumps(row) + '\n')
    assert all(hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest
               for path, digest in protocol['source_sha256'].items())
    summary = {'status': 'FINISHED', 'samples': len(results),
               'statuses': dict(Counter(row['status'] for row in results)),
               'claims': sum(row.get('claims', 0) for row in results),
               'claims_with_hour_mentions': sum(row.get('hour_mentions', 0) for row in results),
               'clinical_validation': False}
    (root / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary), flush=True)


if __name__ == '__main__':
    asyncio.run(main())
