"""Retry only rejected citation outputs from the fixed 50-assertion review."""
import ast
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, '/data/clinical-trajectory-matcher/src')
from clinical_matcher.config import Settings
from clinical_matcher.providers import Providers
from clinical_matcher.store import Store

root = Path(__file__).resolve().parent
parent = root.parent / 'assertion50-original-review-v1'
os.umask(0o077)
source = ast.parse((parent / 'run.py').read_text())
definitions = [node for node in source.body
               if isinstance(node, ast.FunctionDef) and node.name == 'validate'
               or isinstance(node, ast.Assign)
               and any(isinstance(target, ast.Name) and target.id == 'PROMPT' for target in node.targets)]
namespace = {}
exec(compile(ast.Module(body=definitions, type_ignores=[]), str(parent / 'run.py'), 'exec'), namespace)
validate = namespace['validate']
prompt = namespace['PROMPT']
settings = Settings.load(Path('/data/clinical-trajectory-matcher'))
provider = Providers(settings, Store(settings))
cases = []
for path in sorted(parent.glob('U*.private.json')):
    record = json.loads(path.read_text())
    calls = [('partition', i, request, call)
             for i, (request, call) in enumerate(zip(record['requests'], record['responses']))]
    calls.extend(('combined', i, call['request'], call)
                 for i, call in enumerate(record.get('combined_reviews', [])))
    for stage, index, request, call in calls:
        if not call.get('error_type'):
            continue
        error = call['error_type']
        if isinstance(call.get('output'), dict):
            try:
                validate(request, call['output'])
            except ValueError as exc:
                error = str(exc)
        cases.append((path, stage, index, request, error))
assert len(cases) == 5


async def main():
    limit = asyncio.Semaphore(2)

    async def retry(number, item):
        path, stage, index, request, reason = item
        details = {'sample': path.name, 'stage': stage, 'call_index': index, 'prior_error': reason}
        proof = {**details, 'parent_sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'request': request}
        async with limit:
            try:
                async with asyncio.timeout(90):
                    proposed, model = await provider.chat(
                        prompt + '\n上一轮引用结构未通过。逐条输出所给陈述的编号，来源只选本次 original_spans 中的完整编号，不重复。保留提供的比较时点与日期精度。校验错误类型：' + reason,
                        json.dumps(request, ensure_ascii=False), 'verify')
                proof.update(model=model, proposed=proposed)
                validate(request, proposed)
                details['status'] = 'VALIDATED'
            except Exception as exc:
                details.update(status='REJECTED', error_type=type(exc).__name__)
        (root / f'R{number:02d}.private.json').write_text(json.dumps({**proof, 'result': details}, ensure_ascii=False, indent=2))
        return details

    results = await asyncio.gather(*(retry(index, item) for index, item in enumerate(cases, 1)))
    report = {'status': 'FINISHED', 'calls': len(results),
              'statuses': dict(Counter(item['status'] for item in results)),
              'prior_errors': dict(Counter(item['prior_error'] for item in results)),
              'scope': 'one correction for each rejected source-review call; prior outcomes preserved'}
    (root / 'summary.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report), flush=True)


asyncio.run(main())
