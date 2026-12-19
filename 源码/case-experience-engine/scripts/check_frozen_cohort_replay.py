"""Read fixed-cohort replay progress without exposing source notes or answers."""
from collections import Counter
import json
from pathlib import Path
import os

root = Path(os.environ.get('REPLAY_AUDIT_ROOT', '/data/.ce-remediation-20261111/frozen-cohort-replay-v4'))
pid = int((root / 'pid').read_text())
try:
    running = str(root / 'run.py').encode() in (Path('/proc') / str(pid) / 'cmdline').read_bytes().split(b'\0')
except FileNotFoundError:
    running = False
results = [json.loads(path.read_text()) for path in sorted(root.glob('Q*.result.json'))]
terminal = None
for line in (root / 'run.private.log').read_text().splitlines():
    try:
        row = json.loads(line)
    except ValueError:
        continue
    if row.get('status') == 'FINISHED':
        terminal = row
print(json.dumps({'running': running, 'pid': pid, 'completed_queries': len(results),
    'statuses': dict(Counter(row['status'] for row in results)),
    'experience_statuses': dict(Counter(row.get('experience_status') for row in results)),
    'experience_used_count': sum(row.get('experience_used') is True for row in results),
    'terminal': terminal}, indent=2))
