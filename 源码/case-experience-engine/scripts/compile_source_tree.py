"""Compile submitted Python source without running it or creating bytecode."""
import argparse
import hashlib
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('roots', nargs='+', type=Path)
    args = parser.parse_args()
    rows = []
    failed = False
    for root in args.roots:
        root = root.resolve()
        paths = set(root.glob('*.py'))
        for folder in ('src', 'scripts', 'tests'):
            paths.update((root / folder).rglob('*.py'))
        errors = []
        fingerprints = {}
        for path in sorted(paths):
            source = path.read_bytes()
            fingerprints[path.relative_to(root).as_posix()] = hashlib.sha256(source).hexdigest()
            try:
                compile(source, str(path), 'exec')
            except SyntaxError as exc:
                errors.append({'file': path.relative_to(root).as_posix(),
                    'line': exc.lineno, 'type': type(exc).__name__})
        failed |= bool(errors) or not paths
        rows.append({'project': root.name, 'compiled_files': len(paths), 'errors': errors,
            'source_sha256': hashlib.sha256(json.dumps(fingerprints, sort_keys=True).encode()).hexdigest()})
    print(json.dumps({'passed': not failed, 'projects': rows}, indent=2))
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
