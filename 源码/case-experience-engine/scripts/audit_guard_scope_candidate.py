"""Verify the guard experiment against frozen inputs and actual model responses."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import re


def read(path):
    return json.loads(path.read_bytes())


def audit(root):
    frozen = root / 'inputs.private.json'
    rows = read(frozen)
    launch = read(root / 'launch.json')
    prompt = root / 'prompts' / 'guard.txt'
    assert hashlib.sha256(prompt.read_bytes()).hexdigest() == launch['prompt_sha256']
    counts = Counter()
    transitions = Counter()
    expected_flags = Counter()
    seen = set()
    for path in sorted((root / 'traces').glob('*/comparison_result.json')):
        trace = path.parent
        index = int(trace.name.split('_')[2])
        assert index not in seen
        seen.add(index)
        kind, payload, previous, expected = rows[index]
        assert read(trace / 'comparison_input.json') == {
            'kind': kind, 'previous_flags': previous, 'expected': expected,
        }
        result = read(path)
        assert result['kind'] == kind
        if 'error_type' in result:
            counts['execution_error'] += 1
            continue
        calls = [read(file) for file in trace.glob('model_guard_*.json')
                 if not file.name.endswith(('_failure.json', '_http_error.json'))]
        call, = calls
        assert call['status'] == 'validated'
        assert call['messages'][0]['content'].startswith(prompt.read_text())
        wire = call['messages'][1]['content']
        assert hashlib.sha256(wire.encode()).hexdigest() == call['encoded_input_sha256']
        assert json.loads(wire) == payload
        raw = call['raw_response']['choices'][0]
        assert raw.get('finish_reason') in (None, 'stop')
        content = raw['message']['content']
        fenced = re.fullmatch(r'\s*```(?:json)?\s*\n(.*?)\n```\s*', content, re.DOTALL)
        flags = json.loads(fenced.group(1) if fenced else content)
        assert flags == call['output'] == result['flags']
        assert set(flags) == set(previous) and all(type(flag) is bool for flag in flags.values())
        if expected:
            expected_flags[expected] += 1
            status = 'expected_flag_detected' if flags[expected] else 'expected_flag_missed'
            counts['baseline_expected_flag_detected'] += previous[expected]
        elif kind == 'planted_challenge':
            status = 'control_rejected' if any(flags.values()) else 'control_passed'
        else:
            assert 'CASE_EXPERIENCE' not in payload and any(previous.values())
            status = 'unlabeled_still_rejected' if any(flags.values()) else 'unlabeled_changed_to_pass'
        assert status == result['result']
        counts[status] += 1
        for flag in flags:
            if flags[flag] != previous[flag]:
                transitions[(kind, flag, flags[flag])] += 1
    summary_path = root / 'summary.json'
    digest = hashlib.sha256(frozen.read_bytes()).hexdigest()
    if summary_path.is_file():
        summary = read(summary_path)
        assert summary['status'] == 'FINISHED' and len(seen) == summary['planned'] == len(rows)
        assert summary['frozen_inputs_sha256'] == digest
        assert summary['counts'] == {key: n for key, n in counts.items()
                                    if key != 'baseline_expected_flag_detected'}
    return {'status': 'VERIFIED' if summary_path.is_file() else 'VERIFIED_PARTIAL',
            'planned': len(rows), 'completed': len(seen), 'counts': dict(counts),
            'expected_flags_checked': dict(expected_flags), 'frozen_inputs_sha256': digest,
            'flag_changes': [{'kind': kind, 'flag': flag, 'new_value': new, 'count': count}
                             for (kind, flag, new), count in sorted(transitions.items())],
            'ordinary_drafts_have_gold_labels': False}


if __name__ == '__main__':
    print(json.dumps(audit(Path(REPLAY_ROOT))))
