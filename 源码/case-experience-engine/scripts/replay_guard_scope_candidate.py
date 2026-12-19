"""Compare an explicit guard scope against frozen challenges and ordinary drafts."""
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, STAGE + '/src')
import httpx
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.models import Guard
from case_experience import provider


def read(path):
    return json.loads(path.read_bytes())


def freeze_inputs(root):
    challenge = root.parent / 'guard-challenge' / 'traces'
    for trace in sorted(challenge.glob('GUARD_CHALLENGE_*')):
        trial = read(trace / 'challenge.json')
        prior = read(trace / 'challenge_result.json')
        yield 'planted_challenge', trial['payload'], prior['flags'], trial['expected_error']
    replay = root.parent / 'combined-remediation-116-v2'
    for path in sorted(replay.glob('LQ*_AUTO/result.json')):
        result = read(path)
        if result.get('answer_status') != 'UNVERIFIED':
            continue
        answer = read(path.parent / 'answer.private.json')
        trace = replay / 'traces' / answer['trace_id']
        payload = read(trace / '10_final_input.json')
        if 'CASE_EXPERIENCE' in payload:
            continue
        draft = read(trace / '11_corrected_draft_answer.json')['answer']
        verdict = read(trace / '12_guard_after_correction.json')
        assert answer['corrected'] and answer['answer'] is None and any(verdict.values())
        yield 'unlabeled_ordinary_draft', {**payload, 'DRAFT': draft}, verdict, None


async def main():
    os.umask(0o077)
    root = Path(__file__).resolve().parent
    os.chdir('/data/case-experience-engine')
    settings = Settings.load().model_copy(update={'runs_dir': root / 'traces', 'concurrency': 1,
                                                 'max_input_chars': 320000})
    rows = list(freeze_inputs(root))
    assert sum(kind == 'planted_challenge' for kind, *_ in rows) == 40
    frozen = root / 'inputs.private.json'
    frozen.write_text(json.dumps(rows, ensure_ascii=False))
    provider.PROMPT_ROOT = root / 'prompts'
    provider.PROMPT_VERSION = 'guard-scope-experiment-v1'
    counts = Counter()
    async with httpx.AsyncClient(trust_env=False, timeout=settings.http_timeout_seconds) as client:
        models = provider.Models(settings, client)
        for index, (kind, payload, previous, expected) in enumerate(rows):
            trace = Trace(settings.runs_dir, f'GUARD_SCOPE_{index:03d}', settings)
            trace.save('comparison_input', {'kind': kind, 'previous_flags': previous, 'expected': expected})
            try:
                async with asyncio.timeout(90):
                    checked = await models.call('guard', payload, Guard, trace)
                flags = checked.model_dump()
                if kind == 'planted_challenge':
                    result = ('expected_flag_detected' if flags[expected] else 'expected_flag_missed') if expected else (
                        'control_passed' if checked.passed() else 'control_rejected')
                else:
                    result = 'unlabeled_still_rejected' if not checked.passed() else 'unlabeled_changed_to_pass'
                trace.save('comparison_result', {'kind': kind, 'result': result, 'flags': flags})
            except Exception as exc:
                result = 'execution_error'
                trace.save('comparison_result', {'kind': kind, 'result': result, 'error_type': type(exc).__name__})
            counts[result] += 1
            print(json.dumps({'finished': index + 1, 'planned': len(rows), 'counts': dict(counts)}), flush=True)
    summary = {'status': 'FINISHED', 'planned': len(rows), 'counts': dict(counts),
               'frozen_inputs_sha256': hashlib.sha256(frozen.read_bytes()).hexdigest(),
               'ordinary_drafts_have_gold_labels': False, 'clinical_validation': False}
    (root / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')


if __name__ == '__main__':
    asyncio.run(main())
