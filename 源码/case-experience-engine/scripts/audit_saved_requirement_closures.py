"""Recheck saved source judgments; never change them or rerun clinical models."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

sys.path.insert(0, STAGE + '/src')
spec = importlib.util.spec_from_file_location('case_experience.applicability', PATCH)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
from case_experience.models import Applicability, Plan

root = Path('/data/.ce-remediation-20261111')
rows = []
for scope in ('simple-supported-replay', 'supported-revised-replay', 'frozen-cohort-replay', 'frozen-cohort-replay-v2'):
    for trace in sorted((root / scope / 'traces').glob('*')):
        plan_file = trace / '01_case_plan.json'
        checks_file = trace / '04_applicability.json'
        if not plan_file.exists() or not checks_file.exists():
            continue
        checks = json.loads(checks_file.read_text())
        if not isinstance(checks, list):
            continue
        try:
            plan = Plan.model_validate_json(plan_file.read_text())
        except Exception as exc:
            rows.append({'scope': scope, 'trace_id': trace.name,
                'status': 'PLAN_INVALID', 'type': type(exc).__name__})
            continue
        corrected = []
        authorized_conditions_match = True
        for check in checks:
            raw = Applicability.model_validate(check)
            raw.question_relevant_similarity = []
            raw.important_differences = []
            corrected.append(module.enforce_requirements(raw, plan))
            assert raw.topic_comparisons == Applicability.model_validate(check).topic_comparisons
            for target in raw.eligible_topics:
                pending = [target]
                required = set()
                while pending:
                    topic = pending.pop()
                    if topic in required:
                        continue
                    required.add(topic)
                    rule = next((rule for rule in plan.comparison_requirements if rule.topic == topic), None)
                    if rule:
                        pending.extend(rule.required_topics)
                relations = {row.topic: row.relation for row in raw.topic_comparisons}
                authorized_conditions_match &= all(relations.get(topic) == 'MATCH' for topic in required)
        rows.append({'scope': scope, 'trace_id': trace.name,
            'input_sha256': hashlib.sha256(plan_file.read_bytes() + checks_file.read_bytes()).hexdigest(),
            'checked_cases': len(checks),
            'original_usable': sum(bool(row.get('eligible_topics')) for row in checks),
            'corrected_usable': sum(bool(row.eligible_topics) for row in corrected),
            'all_authorized_prerequisites_match': authorized_conditions_match})
print(json.dumps({'scope': 'saved source judgments only; no new end-to-end result',
    'source_judgments_changed': False, 'rows': rows}, indent=2))
