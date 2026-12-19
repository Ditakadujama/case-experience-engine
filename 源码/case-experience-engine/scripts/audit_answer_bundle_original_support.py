"""Map original-note review coverage to units supplied to the answer model."""
from collections import Counter
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audit(replay, originals, integrity):
    answer_path, = replay.glob('LQ*_AUTO/answer.private.json')
    answer = read(answer_path)
    trace = replay / 'traces' / answer['trace_id']
    assert answer['status'] == answer['experience']['status'] == 'READY'
    bundle = read(trace / '10_final_input.json')['CASE_EXPERIENCE']
    assert bundle == answer['experience']['case_experience_bundle']
    literal = originals / 'literal'
    bindings = literal / 'bindings.private.json'
    assert sha(bindings) == read(literal / 'summary.json')['bindings_sha256']
    rows = read(bindings)
    assert all(row['trace'] == str(trace) for row in rows)
    indexed = {(row['case_id'], row['group'], row['index']): row for row in rows}
    assert len(indexed) == len(rows)
    prepared = originals / 'timed'
    slices = {row['case_id']: row for row in read(trace / '05_case_evidence.json')}
    units = bundle['case_evidence_units']
    units_by_id = {unit['id']: unit for unit in units}
    assert len(units_by_id) == len(units)
    statuses = {}
    for unit in units:
        case, group, index = unit['id'].rsplit('/', 2)
        assert (case, group) == (unit['case_id'], unit['category'])
        index = int(index)
        claim = slices[case][group][index]
        assert all(unit[field] == value for field, value in claim.items())
        row = indexed[case, group, index]
        assert row['claim_sha256'] == hashlib.sha256(unit['text'].encode()).hexdigest()
        sample = row['original_review_input']
        if sample is None:
            statuses[unit['id']] = 'NO_BOUND_ORIGINAL'
            continue
        name = sample + '.private.json'
        frozen = read(prepared / name)
        assert frozen['claim_sha256'] == row['claim_sha256']
        if name not in integrity['result_file_sha256']:
            statuses[unit['id']] = 'PENDING'
            continue
        path = originals / 'review' / name
        assert sha(path) == integrity['result_file_sha256'][name]
        result = read(path)
        assert result['parent_sha256'] == sha(prepared / name)
        statuses[unit['id']] = result['result']['status']
    pattern_fields = ('diagnostic_patterns', 'trajectory_branches', 'risk_patterns', 'treatment_paths',
                      'response_patterns', 'outcome_patterns')
    referenced = {ref for field in pattern_fields for pattern in bundle[field]
                  for ref in pattern['evidence_refs']}
    referenced.update(ref for pattern in bundle['contrastive_patterns']
                      for ref in pattern['branch_evidence_refs'])
    assert referenced <= units_by_id.keys()
    return {
        'supplied_units': dict(Counter(statuses.values())),
        'pattern_referenced_units': dict(Counter(statuses[ref] for ref in referenced)),
        'supplied_cases': len({unit['case_id'] for unit in units}),
        'review_units_checked': integrity['counts']['review_units'],
        'review_integrity_status': integrity['status'],
        'clinical_validation': False,
    }
