"""Correct failed source-review calls once while following a verified parent process."""
import ast
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, MATCHER_STAGE + '/src')
from clinical_matcher.config import Settings
from clinical_matcher.providers import Providers
from clinical_matcher.store import Store


def read(path):
    return json.loads(path.read_bytes())


async def main():
    os.umask(0o077)
    parent = Path(REVIEW_ROOT)
    root = Path(__file__).resolve().parent
    tree = ast.parse((parent / 'run.py').read_text())
    definitions = [node for node in tree.body
                   if isinstance(node, ast.FunctionDef) and node.name == 'validate'
                   or isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
                       and target.id == 'PROMPT' for target in node.targets)]
    namespace = {}
    exec(compile(ast.Module(body=definitions, type_ignores=[]), 'review', 'exec'), namespace)
    settings = Settings.load(Path('/data/clinical-trajectory-matcher'))
    provider = Providers(settings, Store(settings))
    done = set()
    for previous in PREVIOUS_RECHECKS:
        for path in Path(previous).glob('R*.private.json'):
            row = read(path)
            done.add((row['sample'], row['stage'], row['call_index']))
    files_seen = set()
    counts = Counter()
    while True:
        proc = Path('/proc') / str(REVIEW_PID)
        try:
            live = ((proc / 'stat').read_text().rsplit(')', 1)[1].split()[0] not in {'Z', 'X'}
                    and os.fsencode(parent / 'run.py') in (proc / 'cmdline').read_bytes().split(b'\0'))
        except FileNotFoundError:
            live = False
        for path in sorted(parent.glob('U*.private.json')):
            if path in files_seen:
                continue
            data = path.read_bytes()
            try:
                record = json.loads(data)
            except json.JSONDecodeError:
                continue
            calls = [('partition', i, req, call) for i, (req, call)
                     in enumerate(zip(record['requests'], record['responses']))]
            calls.extend(('combined', i, call['request'], call)
                         for i, call in enumerate(record['combined_reviews']))
            for stage, index, request, prior in calls:
                key = (path.name, stage, index)
                if not prior.get('error_type') or key in done:
                    continue
                proof = {'sample': path.name, 'stage': stage, 'call_index': index,
                         'parent_sha256': hashlib.sha256(data).hexdigest(), 'request': request}
                try:
                    encoded = json.dumps(request, ensure_ascii=False)
                    if len(encoded) > 100000:
                        raise ValueError('request_above_review_budget')
                    async with asyncio.timeout(90):
                        proposed, model = await provider.chat(
                            namespace['PROMPT'] + '\n上次调用未通过校验。本次每条陈述只输出一次，引用编号必须取自本次原文片段，不重复。保留原文时间和动作状态。',
                            encoded, 'verify')
                    proof.update(proposed=proposed, model=model)
                    namespace['validate'](request, proposed)
                    proof['status'] = 'VALIDATED'
                except Exception as exc:
                    proof.update(status='REJECTED', error_type=type(exc).__name__)
                target = root / f'{path.stem}-{stage}-{index}.json'
                with target.open('x') as stream:
                    json.dump(proof, stream, ensure_ascii=False)
                done.add(key)
                counts[proof['status']] += 1
            files_seen.add(path)
        if not live:
            break
        await asyncio.sleep(30)
    summary = {'status': 'FINISHED', 'corrected_calls': sum(counts.values()),
               'statuses': dict(counts), 'parent_files_seen': len(files_seen),
               'parent_summary_present': (parent / 'summary.json').is_file()}
    (root / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary), flush=True)


if __name__ == '__main__':
    asyncio.run(main())
