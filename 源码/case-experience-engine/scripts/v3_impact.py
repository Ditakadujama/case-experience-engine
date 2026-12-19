"""Decide rerun scope for v3 from the ACTUAL generation payloads, per patient and arm."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import repair_trajectory50 as R  # noqa: E402

V3 = ROOT / 'data/experiments/trajectory50_v3_20261013'
V2 = ROOT / 'data/experiments/trajectory50_repaired_20261013_v2'


def payload_for(sid, arm, mapping):
    """Payload actually sent for the answer currently in force for this arm."""
    path = Path(mapping['prediction_files'][arm])
    result = R.read(path)
    trace = R.relocate(result['trace_path'])
    return R.read(trace / 'final_input.json'), result


def forbidden_terms(review):
    terms = []
    for q in review.get('quarantined_documents', []):
        terms.append((q['document_id'], q.get('scope', 'document'),
                      q['excluded_quote'] if q.get('scope') == 'span' else None))
    return terms


def main():
    mapping_dir = V2 / 'evaluator_only/mapping'
    out = {}
    for path in sorted((V3 / 'source_reviews').glob('*.json')):
        sid = path.stem
        review = R.read(path)
        mapping = R.read(mapping_dir / f'{sid}.json')
        terms = forbidden_terms(review)
        impacted = []
        checks = []
        for arm in ('A', 'B', 'C', 'D'):
            payload, result = payload_for(sid, arm, mapping)
            text = json.dumps(payload, ensure_ascii=False)
            hits = [doc for doc, scope, quote in terms if (quote if scope == 'span' else doc) in text]
            checks.append({'arm': arm, 'status': result['status'], 'hits': sorted(set(hits))})
            impacted += hits
        value = {'study_id': sid, 'requires_rerun': bool(impacted),
                 'impacted_documents': sorted(set(impacted)),
                 'answer_source': 'v2_rerun' if mapping['input_impact']['requires_rerun'] else 'original',
                 'arm_checks': checks}
        out[sid] = value
        (V3 / 'input_impact').mkdir(parents=True, exist_ok=True)
        (V3 / 'input_impact' / f'{sid}.json').write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    rerun = [s for s, v in out.items() if v['requires_rerun']]
    print(json.dumps({'patients': len(out), 'requires_rerun': rerun}, ensure_ascii=False))


if __name__ == '__main__':
    main()
