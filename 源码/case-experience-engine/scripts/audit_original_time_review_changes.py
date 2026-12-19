"""Compare finished source-review outcomes while keeping changed conditions explicit."""
from collections import Counter
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    base = Path(BASE)
    original = base / 'retained-slice-original-review-v1'
    prepared = base / 'retained-original-time-context-v2'
    revised = base / 'retained-original-time-review-v1'
    units = Counter()
    clauses = Counter()
    counts = Counter()
    for path in sorted(revised.glob('U*.private.json')):
        try:
            current = read(path)
        except json.JSONDecodeError:
            continue
        source = prepared / path.name
        assert sha(source) == current['parent_sha256']
        old_input = read(base / 'retained-slice-literal-originals-v3/prepared' / path.name)
        new_input = read(source)
        assert old_input['request']['clauses'] == new_input['request']['clauses']
        assert old_input['request']['original_documents'] == new_input['request']['original_documents']
        unit = path.stem.removesuffix('.private')
        baseline = BASELINE['unit_results'][unit]
        assert sha(original / path.name) == baseline['parent_sha256']
        assert set(baseline['clauses']) == {row['clause_id'] for row in current['clause_outcomes']}
        units[(baseline['status'], current['result']['status'])] += 1
        for row in current['clause_outcomes']:
            clauses[(baseline['clauses'][row['clause_id']], row['status'])] += 1
        counts['paired_units'] += 1
    print(json.dumps({
        'status': 'VERIFIED_AVAILABLE_PAIRS', 'counts': dict(counts),
        'unit_transitions': [{'before': old, 'after': new, 'count': n}
                             for (old, new), n in sorted(units.items())],
        'clause_transitions': [{'before': old, 'after': new, 'count': n}
                               for (old, new), n in sorted(clauses.items())],
        'conditions': 'same claims and originals; comparison-time context and combined-input budget updated',
        'clinical_validation': False,
    }))


if __name__ == '__main__':
    main()
