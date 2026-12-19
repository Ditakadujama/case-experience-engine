"""Submit one bounded production vector-only repair batch after a fresh audit."""
import json
from pathlib import Path

from direct_server_check import execute

HOOK = """
def submit_batch(settings, expected, present):
    groups = defaultdict(set)
    for point, (case, _, _) in expected.items():
        groups[case].add(point)
    selected = []
    expected_points = 0
    missing_points = 0
    for case, points in sorted(groups.items(), key=lambda item: (len(item[1]), item[0])):
        if not points - present:
            continue
        if len(selected) >= 8 or expected_points + len(points) > 256:
            break
        selected.append(case)
        expected_points += len(points)
        missing_points += len(points - present)
    if not selected:
        return {'status':'NO_BOUNDED_BATCH' if any(points - present for points in groups.values()) else 'ALL_MATCHED'}
    db = pymysql.connect(host=settings.state_db_host, port=settings.state_db_port,
        user=settings.state_db_user, password=settings.state_db_password,
        database=settings.state_db_name, connect_timeout=6, read_timeout=6)
    with db, db.cursor() as cursor:
        cursor.execute('START TRANSACTION READ ONLY')
        cursor.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')")
        if cursor.fetchone()[0]:
            return {'status':'DEFERRED_ACTIVE_JOB'}
        db.rollback()
    opener = build_opener(ProxyHandler({}))
    payload = {'case_ids': selected, 'vectors_only': True}
    request = Request('http://127.0.0.1:8765/api/build', json.dumps(payload).encode(),
        {'Content-Type':'application/json'})
    with opener.open(request, timeout=10) as response:
        job = json.load(response)
    return {'status':'SUBMITTED', 'job_id':job['job_id'], 'cases':len(selected),
        'expected_points':expected_points, 'missing_points':missing_points}
"""


if __name__ == '__main__':
    audit = Path(__file__).with_name('audit_active_vectors.py').read_text()
    marker = "    counts['cases_missing_expected_vectors'] = len(missing_cases)"
    entry = 'print(json.dumps(audit(), indent=2))'
    assert audit.count(marker) == audit.count(entry) == 1
    remote = audit.replace(marker, marker + '\n    batch = submit_batch(settings, expected, present)')
    remote = remote.replace("'counts': dict(counts) |", "'batch': batch, 'counts': dict(counts) |")
    result = json.loads(execute(remote.replace(entry, HOOK+'\n'+entry), timeout=65))
    print(json.dumps(result, indent=2))
