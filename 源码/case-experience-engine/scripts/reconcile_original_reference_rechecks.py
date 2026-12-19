"""Merge final citation corrections into the verified original-review inventory."""
import ast
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, STAGE + '/src')
from case_experience.source_review import reconcile_combined_verdict


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    base = Path(BASE)
    parent = Path(globals().get('REVIEW_ROOT', base / 'retained-slice-original-review-v1'))
    retry_roots = [Path(p) for p in globals().get('CORRECTION_ROOTS',
                   [base / 'retained-original-reference-recheck-v1'])]
    partial = globals().get('ALLOW_PARTIAL', False)
    tree = ast.parse((parent / 'run.py').read_text())
    namespace = {}
    exec(compile(ast.Module(body=[node for node in tree.body
         if isinstance(node, ast.FunctionDef) and node.name == 'validate'],
         type_ignores=[]), 'validate', 'exec'), namespace)
    replacements = {}
    correction_files = [path for root in retry_roots for pattern in ('R*.private.json', 'U*.json')
                        for path in root.glob(pattern)]
    for path in correction_files:
        try:
            row = read(path)
        except json.JSONDecodeError:
            if partial:
                continue
            raise
        source = parent / row['sample']
        assert sha(source) == row['parent_sha256']
        original = read(source)
        index = row['call_index']
        request = (original['requests'][index] if row['stage'] == 'partition'
                   else original['combined_reviews'][index]['request'])
        assert request == row['request']
        if row.get('result', row)['status'] != 'VALIDATED':
            continue
        namespace['validate'](request, row['proposed'])
        key = (row['sample'], row['stage'], index)
        assert key not in replacements
        replacements[key] = row['proposed']
    combined = {}
    for name, checked in globals().get('RECONCILED', {}).get('verified_runs', {}).items():
        assert checked['status'] == 'VERIFIED'
        for filename, digest in checked['result_file_sha256'].items():
            path = base / name / filename
            assert sha(path) == digest
            unit, index = path.stem.rsplit('-', 1)
            combined[(unit + '.json', int(index))] = read(path)['status']
    counts = Counter()
    clauses = Counter()
    unit_results = {}
    for path in sorted(parent.glob('U*.private.json')):
        try:
            row = read(path)
        except json.JSONDecodeError:
            if partial:
                continue
            raise
        outcomes = {}
        for old in row['clause_outcomes']:
            identifier = old['clause_id']
            values = []
            failed = False
            for index, call in enumerate(row['responses']):
                output = replacements.get((path.name, 'partition', index))
                if output is None:
                    if call.get('error_type'):
                        failed = True
                        continue
                    output = call['output']
                values.extend(item for item in output['clauses'] if item['id'] == identifier)
            labels = {item['verdict'] for item in values}
            if failed:
                status = 'REVIEW_INCOMPLETE'
            elif {'CONTRADICTED', 'SUPPORTED'} <= labels:
                status = 'CONFLICTING_MODEL_JUDGMENTS'
            else:
                status = next((v for v in ('CONTRADICTED', 'SUPPORTED', 'PARTIAL')
                               if v in labels), 'NOT_FOUND')
            for index, call in enumerate(row['combined_reviews']):
                if call['clause_id'] != identifier:
                    continue
                if failed:
                    continue
                output = replacements.get((path.name, 'combined', index))
                if output is not None:
                    status = reconcile_combined_verdict(labels, output['clauses'][0]['verdict'])
                elif (path.name, index) in combined:
                    status = combined[(path.name, index)]
                elif call.get('error_type'):
                    status = 'REVIEW_INCOMPLETE'
                else:
                    status = reconcile_combined_verdict(labels, call['output']['clauses'][0]['verdict'])
            outcomes[identifier] = status
        assert outcomes
        if not partial:
            assert 'REVIEW_INCOMPLETE' not in outcomes.values()
        unit = ('REVIEW_INCOMPLETE' if 'REVIEW_INCOMPLETE' in outcomes.values() else
                'MODEL_SUPPORT_ALL' if all(v == 'SUPPORTED' for v in outcomes.values())
                else 'MODEL_SUPPORT_INCOMPLETE')
        counts[unit] += 1
        clauses.update(outcomes.values())
        unit_results[path.stem.removesuffix('.private')] = {
            'status': unit, 'clauses': outcomes, 'parent_sha256': sha(path)}
    if not partial:
        assert len(unit_results) == RECONCILED['reviewed_units'] == 173
    print(json.dumps({'status': 'VERIFIED_PARTIAL_RECONCILIATION' if partial else 'VERIFIED_FINAL_RECONCILIATION',
                      'reviewed_units': len(unit_results),
                      'unit_statuses': dict(counts), 'clause_statuses': dict(clauses),
                      'unit_results': unit_results, 'clinical_validation': False}))


if __name__ == '__main__':
    main()
