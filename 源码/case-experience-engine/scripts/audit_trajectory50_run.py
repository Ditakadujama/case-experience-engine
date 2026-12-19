"""Independent audit of the frozen 50-patient run: bindings, arm symmetry, library state."""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_trajectory50_experiment as r50

OUT = r50.OUT
read = r50.read


def trace_dir(sid, arm, result):
    """Authoritative trace is the one the terminal result binds to.

    Chunked execution can leave a directory behind for an attempt that was cut off
    before a guard/result existed; those are counted, never used.
    """
    directory = Path(result['trace_path'])
    assert directory.exists(), f'MISSING_TRACE {sid}_{arm}'
    others = [p for p in Path(OUT / 'prediction_traces').glob(f'{sid}_{arm}_*') if p != directory]
    return directory, len(others)


def audit():
    report = {'checks': [], 'problems': []}
    add = report['checks'].append
    manifest = r50.assert_frozen()
    add('frozen manifest, protocol, code and artifact hashes verified')
    if r50.previous.bank_hash() != manifest['bank_hash']:
        report['problems'].append('BANK_CHANGED')
    else:
        add('retrieval library hash unchanged (' + manifest['bank_hash'][:16] + ')')

    arms = Counter(); statuses = Counter(); rows = []; corrected = 0; unbound_experience = []; interrupted = 0
    for entry in manifest['patients']:
        sid = entry['study_id']
        payloads = {}
        for arm in r50.ARMS:
            path = OUT / 'predictions' / f'{sid}_{arm}.json'
            if not path.exists():
                report['problems'].append(f'MISSING {path.name}'); continue
            result = read(path); arms[arm] += 1; statuses[result['status']] += 1
            if result['corrected']:
                corrected += 1
            directory, extra = trace_dir(sid, arm, result)
            interrupted += extra
            final = read(directory / 'final_input.json')
            payloads[arm] = final
            forecast = sorted(directory.glob('trajectory_forecast_*.json'))
            variant, enhanced = r50.ARMS[arm]
            if len(forecast) not in (1, 2) or (len(forecast) == 2) != bool(result['corrected']):
                report['problems'].append(f'FORECAST_CALLS {sid}_{arm} {len(forecast)}'); continue
            hashes = set()
            for call_path in forecast:
                call = read(call_path)
                hashes.add(call['input_hash'])
                if not call['messages'][0]['content'].startswith(manifest['prompts'][variant]):
                    report['problems'].append(f'PROMPT_MISMATCH {sid}_{arm}')
                if call['model'] != manifest['configuration']['reasoner_model']:
                    report['problems'].append(f'MODEL_MISMATCH {sid}_{arm}')
            # The draft call uses the frozen input; a correction call additionally
            # carries DRAFT and GUARD_ERRORS, so it hashes differently by design.
            if result['input_hash'] not in hashes:
                report['problems'].append(f'FORECAST_INPUT {sid}_{arm}')
            if r50.base.digest(payloads[arm]) != result['input_hash']:
                report['problems'].append(f'INPUT_HASH {sid}_{arm}')
            if enhanced != ('CASE_EXPERIENCE' in payloads[arm]):
                report['problems'].append(f'EXPERIENCE_PRESENCE {sid}_{arm}')
            if enhanced and result['experience_hash'] != entry['experience_hash']:
                report['problems'].append(f'EXPERIENCE_BINDING {sid}_{arm}')
            if not enhanced and result['experience_hash'] is not None:
                report['problems'].append(f'UNEXPECTED_EXPERIENCE {sid}_{arm}')
            if enhanced and payloads[arm]['CASE_EXPERIENCE'] != read(OUT / 'experience' / f'{sid}.json')['bundle']:
                unbound_experience.append(f'{sid}_{arm}')
        if len(payloads) == 4:
            stripped = {a: {k: v for k, v in p.items() if k != 'CASE_EXPERIENCE'} for a, p in payloads.items()}
            if len({r50.base.digest(v) for v in stripped.values()}) != 1:
                report['problems'].append(f'ARM_INPUTS_DIFFER {sid}')
            if len({r50.base.digest(payloads[a]) for a in ('A', 'C')}) != 1:
                report['problems'].append(f'NO_EXPERIENCE_ARMS_DIFFER {sid}')
            if len({r50.base.digest(payloads[a]) for a in ('B', 'D')}) != 1:
                report['problems'].append(f'EXPERIENCE_ARMS_DIFFER {sid}')
        rows.append({'study_id': sid, 'corrected': sum(read(OUT / 'predictions' / f'{sid}_{a}.json')['corrected']
                                                       for a in r50.ARMS
                                                       if (OUT / 'predictions' / f'{sid}_{a}.json').exists()),
                     'statuses': {a: read(OUT / 'predictions' / f'{sid}_{a}.json')['status']
                                  for a in r50.ARMS if (OUT / 'predictions' / f'{sid}_{a}.json').exists()}})
    if unbound_experience:
        report['problems'].append(f'EXPERIENCE_PAYLOAD_NOT_THE_FROZEN_BUNDLE {unbound_experience[:5]}')
    add(f'{sum(arms.values())} forecast files bound to frozen inputs; arms {dict(arms)}; statuses {dict(statuses)}; '
        f'guard-corrected attempts {corrected}; interrupted non-terminal trace directories {interrupted} '
        f'(chunked execution only, never counted as an answer)')
    add('per-patient arm symmetry verified: A==C without experience, B==D with the same frozen bundle, '
        'all four identical once CASE_EXPERIENCE is removed')
    report.update(statuses=dict(statuses), patients=rows, corrected=corrected, interrupted_attempts=interrupted,
                  status='PASS' if not report['problems'] else 'FAIL',
                  scope=('artifact/call binding, arm symmetry, prompt variant, guard correction count and '
                         'library immutability; not clinical adjudication'))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUT / 'audit.json')
    args = parser.parse_args()
    report = audit()
    r50.write(args.output, report)
    print(json.dumps({k: report[k] for k in ('status', 'statuses', 'corrected')}, ensure_ascii=False))
    if report['problems']:
        print(json.dumps(report['problems'][:20], ensure_ascii=False))


if __name__ == '__main__':
    main()
