"""Retry saved combined source reviews rejected by the local request budget."""
import ast
import asyncio
from collections import Counter
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, MATCHER_STAGE + '/src')
sys.path.insert(0, EXPERIENCE_STAGE + '/src')
from case_experience.source_review import reconcile_combined_verdict
from clinical_matcher.config import Settings
from clinical_matcher.providers import Providers
from clinical_matcher.store import Store


def digest(data):
    return hashlib.sha256(data).hexdigest()


async def main():
    os.umask(0o077)
    review = Path(REVIEW_ROOT)
    root = Path(__file__).resolve().parent
    source = ast.parse((review / 'run.py').read_text())
    definitions = [node for node in source.body
                   if isinstance(node, ast.FunctionDef) and node.name == 'validate'
                   or isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
                       and target.id == 'PROMPT' for target in node.targets)]
    namespace = {}
    exec(compile(ast.Module(body=definitions, type_ignores=[]), 'original_review', 'exec'), namespace)
    prompt = namespace['PROMPT']
    validate = namespace['validate']
    settings = replace(Settings.load(Path('/data/clinical-trajectory-matcher')),
                       provider_audit_dir=root / 'model_calls', provider_audit_run_id=root.name)
    provider = Providers(settings, Store(settings))
    previously_retried = {path.name for directory in globals().get('PREVIOUS_RECHECKS', ())
                          for path in Path(directory).glob('U*.json')}
    minimum_chars = globals().get('MIN_INPUT_CHARS', 22000)
    maximum_chars = globals().get('MAX_INPUT_CHARS', 60000)
    assert 22000 <= minimum_chars < maximum_chars
    counts = Counter()

    async def check_file(path):
        data = path.read_bytes()
        try:
            record = json.loads(data)
        except json.JSONDecodeError:
            return False
        for index, prior in enumerate(record.get('combined_reviews', [])):
            name = f'{path.stem}-{index}.json'
            if name in previously_retried:
                continue
            request = prior['request']
            encoded = json.dumps(request, ensure_ascii=False)
            if (prior.get('error_type') != 'ValueError' or 'output' in prior
                    or not minimum_chars < len(encoded) <= maximum_chars):
                continue
            identifier = prior['clause_id']
            old = next(row for row in record['clause_outcomes'] if row['clause_id'] == identifier)
            assert old['status'] == 'REVIEW_INCOMPLETE'
            assert all(not call.get('error_type') for call in record['responses'])
            evidence = {'parent_sha256': digest(data), 'combined_call_index': index,
                        'request': request, 'input_chars': len(encoded)}
            try:
                async with asyncio.timeout(90):
                    response, model = await provider.chat(
                        prompt + '\n本次提供同一陈述在多个原文批次中的相关证据，按给定的完整证据重新判断。',
                        encoded, 'verify')
                evidence.update(output=response, model=model)
                verdict = validate(request, response)[0]['verdict']
                evidence['status'] = reconcile_combined_verdict(
                    {item['verdict'] for item in old['partition_judgments']}, verdict)
            except Exception as exc:
                evidence.update(status='REVIEW_INCOMPLETE', error_type=type(exc).__name__)
            with (root / name).open('x') as stream:
                json.dump(evidence, stream, ensure_ascii=False)
            counts[evidence['status']] += 1
            previously_retried.add(name)
        return True

    def parent_is_live():
        proc = Path('/proc') / str(REVIEW_PID)
        try:
            state = (proc / 'stat').read_text().rsplit(')', 1)[1].split()[0]
            command = (proc / 'cmdline').read_bytes().split(b'\0')
        except FileNotFoundError:
            return False
        return state not in {'Z', 'X'} and os.fsencode(review / 'run.py') in command

    checked_files = set()
    while True:
        live = 'REVIEW_PID' in globals() and parent_is_live()
        for path in sorted(review.glob('U*.private.json')):
            if path not in checked_files and await check_file(path):
                checked_files.add(path)
        if not live:
            break
        await asyncio.sleep(30)
    summary = {'status': 'FINISHED', 'rechecked': sum(counts.values()),
               'clause_statuses': dict(counts), 'max_input_chars': maximum_chars,
               'review_files_seen': len(checked_files),
               'parent_summary_present': (review / 'summary.json').is_file()}
    (root / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary), flush=True)


if __name__ == '__main__':
    asyncio.run(main())
