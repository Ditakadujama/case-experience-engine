"""Encrypt freshly rotated service logs and delete the plaintext copies.

Called by logrotate after it renames ``*.log`` to ``*.log.<date>``. The archive is
verified by decrypting it back to the recorded plaintext digest before the plaintext
is removed; the key is the same 0600 file used by ``log_retention.py``. Failures are
reported and leave the plaintext in place so nothing is lost silently.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
from time import time

KEY_PATH = Path('/data/.ce-log-key')
AUDIT = Path('/data/logs/retention-audit.jsonl')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def retired_files(directory):
    directory = Path(directory)
    if not directory.is_dir():
        raise SystemExit('missing log directory: ' + str(directory))
    # Rotated names only: service.log.<digits>. Archives end in .enc and must not
    # be matched again, otherwise each run would add another encryption layer.
    return sorted(path for path in directory.iterdir()
                  if path.is_file() and re.fullmatch(r'.+\.log\.\d+', path.name))


def encrypt(path, key):
    archive = path.with_name(path.name + '.enc')
    if archive.exists():
        raise FileExistsError(archive.name)
    before = digest(path)
    result = subprocess.run(
        ['openssl', 'enc', '-aes-256-cbc', '-pbkdf2', '-salt', '-in', str(path),
         '-out', str(archive), '-pass', 'file:' + str(key)],
        capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError('encryption failed: ' + path.name)
    archive.chmod(0o600)
    check = subprocess.run(
        ['openssl', 'enc', '-d', '-aes-256-cbc', '-pbkdf2', '-in', str(archive),
         '-pass', 'file:' + str(key)], capture_output=True)
    if hashlib.sha256(check.stdout).hexdigest() != before:
        archive.unlink()
        raise RuntimeError('round-trip mismatch: ' + path.name)
    path.unlink()
    return {'file': path.name, 'plaintext_sha256': before,
            'archive': archive.name, 'archive_sha256': digest(archive)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('directories', nargs='+')
    parser.add_argument('--key', type=Path, default=KEY_PATH)
    parser.add_argument('--audit', type=Path, default=AUDIT)
    args = parser.parse_args()
    if not args.key.exists():
        raise SystemExit('missing key file')
    records = []
    failures = []
    for directory in args.directories:
        for path in retired_files(directory):
            try:
                records.append({'action': 'rotate_encrypt', 'at': int(time()),
                                'directory': str(path.parent), **encrypt(path, args.key)})
            except FileExistsError as exc:
                failures.append({'file': path.name, 'reason': 'archive_exists', 'detail': str(exc)})
            except Exception as exc:  # keep the plaintext on any failure
                failures.append({'file': path.name, 'reason': type(exc).__name__, 'detail': str(exc)})
    if records:
        args.audit.parent.mkdir(parents=True, exist_ok=True)
        with args.audit.open('a', encoding='utf-8') as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
    print(json.dumps({'encrypted': len(records), 'failed': len(failures),
                      'failures': failures}, ensure_ascii=False))
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
