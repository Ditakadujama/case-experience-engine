"""Measure original-review coverage for each distinct retained case slice."""
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audit(base, reconciled):
    inventory = base / 'retained-slices-full-inventory-v1'
    preparation = base / 'retained-slice-literal-originals-v3'
    review = Path(globals().get('REVIEW_ROOT', base / 'retained-slice-original-review-v1'))
    prepared_inputs = Path(globals().get('PREPARATION_ROOT', preparation / 'prepared'))
    inventory_summary = read(inventory / 'summary.json')
    preparation_summary = read(preparation / 'summary.json')
    details = inventory / 'details.private.json'
    bindings = preparation / 'bindings.private.json'
    assert digest(details) == inventory_summary['details_sha256']
    assert digest(bindings) == preparation_summary['bindings_sha256']
    slice_hashes = defaultdict(list)
    for row in read(details):
        assert row['status'] == 'SUMMARY_SOURCE_BOUND'
        slice_hashes[row['trace']].append(row)
    cases = {}
    for trace, hashes in slice_hashes.items():
        path = Path(trace) / '05_case_evidence.json'
        assert {entry['slice_file_sha256'] for entry in hashes} == {digest(path)}
        rows = read(path)
        assert len(rows) == len(hashes)
        for row, fingerprint in zip(rows, hashes):
            key = (trace, row['case_id'])
            assert key not in cases
            cases[key] = fingerprint['case_query_anchor_hash']
    updates = {}
    for name, checked in reconciled['verified_runs'].items():
        for filename, sha in checked['result_file_sha256'].items():
            path = base / name / filename
            assert digest(path) == sha
            unit, index = path.stem.rsplit('-', 1)
            key = (unit.removesuffix('.private'), int(index))
            assert key not in updates
            updates[key] = read(path)['status']
    claims = defaultdict(set)
    for row in read(bindings):
        group = cases[(row['trace'], row['case_id'])]
        unit = row['original_review_input']
        claims[group].add((row['claim_sha256'], unit))
    statuses = {}
    for unit in {unit for members in claims.values() for _, unit in members if unit}:
        path = review / (unit + '.private.json')
        if not path.is_file():
            continue
        try:
            row = read(path)
        except json.JSONDecodeError:
            continue
        assert digest(prepared_inputs / path.name) == row['parent_sha256']
        final = globals().get('FINAL_RECONCILIATION')
        if final is not None:
            result = final['unit_results'][unit]
            assert digest(path) == result['parent_sha256']
            if result['status'] != 'REVIEW_INCOMPLETE':
                statuses[unit] = result['status'] == 'MODEL_SUPPORT_ALL'
            continue
        changed = {item['clause_id']: updates[(unit, i)]
                   for i, item in enumerate(row['combined_reviews']) if (unit, i) in updates}
        labels = [changed.get(item['clause_id'], item['status']) for item in row['clause_outcomes']]
        if labels and 'REVIEW_INCOMPLETE' not in labels:
            statuses[unit] = all(label == 'SUPPORTED' for label in labels)
    coverage = Counter()
    for members in claims.values():
        labels = [statuses.get(unit) for _, unit in members]
        if all(label is True for label in labels):
            coverage['all_claims_model_supported'] += 1
        elif all(label is not None for label in labels):
            coverage['fully_reviewed_with_unsupported_claims'] += 1
        elif any(label is not None for label in labels):
            coverage['some_claims_reviewed'] += 1
        else:
            coverage['no_completed_claim_review'] += 1
    assert len(claims) == inventory_summary['distinct_summary_source_bound_case_query_anchors']
    return {'status': 'VERIFIED_COVERAGE', 'distinct_slices': len(claims),
            'coverage': dict(coverage), 'clinical_validation': False,
            'scope': 'distinct query/case/anchor groups; every retained claim required for full support'}


if __name__ == '__main__':
    print(json.dumps(audit(Path(BASE), RECONCILED)))
