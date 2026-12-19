"""Second automated pass: original-source binding and action/reason association.

This does not establish precise treatment time or replace clinical adjudication.
Original extraction failures remain preserved in the parent audit directory.
"""
import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

directory = Path(__file__).parent
source = Path('/data/.ce-remediation-20261111/documented-decision-reasons')
sys.path.insert(0, '/data/clinical-trajectory-matcher/src')
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.providers import Providers

settings = Settings.load(Path('/data/clinical-trajectory-matcher'))
provider = Providers(settings, Store(settings))
extract_prompt = '''只提取原始文书明确记载的指定治疗行动及其理由，不作医学推断。
输出JSON：{"action_quote":"完整逐字复制specified_action，不改写也不截短", "reason_documented":true或false,"reason_quote":"连续原文或空串"}。
理由必须明确属于指定行动，其他治疗的理由不可移用；未记载时false和空串。'''
review_prompt = '''审查原始文书与一条治疗理由提取，判断理由是否确由文书明确关联到specified_action。
不能靠一般医学常识补理由，也不能把同段另一项治疗的理由移给指定行动。
输出JSON：{"verdict":"SUPPORTED或NOT_DOCUMENTED或UNSUPPORTED", "support_quote":"连续原文或空串"}。
SUPPORTED只用于提取的理由和行动都存在且原文明示关联，此时support_quote须逐字引用覆盖因由与行动的连续原文。
NOT_DOCUMENTED用于理由提取为false且原文确未明确记载该行动的理由。其余UNSUPPORTED。
不判断疗效因果，不从文书时间推断实施时刻。'''


def valid_extraction(raw, request):
    reason = raw.get('reason_quote')
    documented = raw.get('reason_documented')
    return (type(documented) is bool and isinstance(reason, str)
        and raw.get('action_quote') == request['specified_action']
        and ((documented and len(reason.strip()) >= 4 and reason in request['document'])
             or (not documented and reason == '')))


async def main():
    counts = Counter()
    for path in sorted(source.glob('D*.private.json')):
        old = json.loads(path.read_text())
        request = old['request']
        proposed = old['raw_model_output']
        record = {'sample': old['result']['sample'],
            'original_reference_valid': old['result']['source_reference_valid'],
            'original_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        private = {'original_file': str(path), 'original_sha256': record['original_sha256']}
        try:
            if not valid_extraction(proposed, request):
                async with asyncio.timeout(60):
                    proposed, model = await provider.chat(extract_prompt,
                        json.dumps({**request, 'previous_output': proposed,
                            'validation_feedback': 'action_quote必须完整复制指定行动，不能替换为其他原文。'},
                            ensure_ascii=False), 'verify')
                private['corrected_extraction'] = proposed
                private['correction_model'] = model
            valid = valid_extraction(proposed, request)
            record['final_reference_valid'] = valid
            if not valid:
                record['status'] = 'REFERENCE_REJECTED'
            else:
                async with asyncio.timeout(60):
                    reviewed, model = await provider.chat(review_prompt,
                        json.dumps({**request, 'proposed_extraction': proposed}, ensure_ascii=False), 'verify')
                private.update(review=reviewed, review_model=model)
                verdict = reviewed.get('verdict')
                quote = reviewed.get('support_quote')
                review_valid = (verdict in ('SUPPORTED', 'NOT_DOCUMENTED', 'UNSUPPORTED')
                    and isinstance(quote, str) and (not quote or quote in request['document'])
                    and (verdict != 'SUPPORTED' or (proposed['reason_documented'] and len(quote.strip()) >= 4))
                    and (verdict != 'NOT_DOCUMENTED' or not proposed['reason_documented']))
                record['status'] = verdict if review_valid else 'REVIEW_REJECTED'
                record['reason_documented'] = proposed['reason_documented']
                record['review_source_valid'] = review_valid
            record.update(actual_action_time_verified=False, hour_windows='NOT_GENERATED',
                scope='automated source and association review; not clinician adjudication')
        except Exception as exc:
            record.update(status='EXECUTION_ERROR', type=type(exc).__name__)
        counts[record['status']] += 1
        private['result'] = record
        target = directory / path.name
        target.write_text(json.dumps(private, ensure_ascii=False, indent=2))
        target.chmod(0o600)
        print(json.dumps(record), flush=True)
    print(json.dumps({'status': 'FINISHED', 'counts': dict(counts),
        'original_failures_preserved': True, 'clinical_adjudication': False}), flush=True)


asyncio.run(main())
