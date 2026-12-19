"""Server-only, resumable source sync and backfill in a Shanghai maintenance window.

All paid work goes through the live matcher; this process never opens Qdrant.
"""
import argparse
from collections import Counter
from datetime import datetime, time as day_time, timedelta
import fcntl
import json
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import httpx
from clinical_matcher.config import Settings, VALIDATION_VERSION
from clinical_matcher.models import digest
from clinical_matcher.store import Store

TZ = ZoneInfo('Asia/Shanghai')
TERMINAL = {'completed', 'failed', 'interrupted'}


def window(now, start=2, end=4):
    if not start <= now.hour < end:
        return None
    return datetime.combine(now.date(), day_time(end), TZ)


def save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str))
    temporary.chmod(0o600)
    os.replace(temporary, path)


def inventory(store, settings):
    sources = settings.active_sources()
    condition = ''
    args = [settings.fingerprint()]
    if sources:
        condition = " WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) IN (" + ','.join(['%s']*len(sources)) + ')'
        args.extend(sources)
    with store.connection() as connection:
        rows = connection.execute('''SELECT r.case_key,r.record_key,r.content_hash,r.archive_date,
            COALESCE(JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.status')),'pending') status
            FROM records r LEFT JOIN extracts e ON e.record_key=r.record_key
            AND e.content_hash=r.content_hash AND e.configuration=%s''' + condition +
            ' ORDER BY r.case_key,r.archive_date,r.record_key', args).fetchall()
    grouped = {}
    for row in rows:
        grouped.setdefault(row['case_key'], []).append(row)
    return [{'case_key': key, 'version': digest([settings.fingerprint(), VALIDATION_VERSION,
             [(r['record_key'], r['content_hash']) for r in records]]),
             'records': len(records), 'first_date': str(records[0]['archive_date']),
             'counts': dict(Counter(r['status'] for r in records))}
            for key, records in grouped.items()]


def backlog(cases, state):
    # Stable oldest-first ordering prevents daily arrivals starving old cases.
    pending = [case for case in cases if state['completed'].get(case['case_key']) != case['version']]
    blocked = [case for case in pending if state['failures'].get(case['version'], 0) >= 3]
    runnable = [case for case in pending if case not in blocked]
    runnable.sort(key=lambda case: (state['failures'].get(case['version'], 0), case['first_date'], case['case_key']))
    resume = state.get('resume_case')
    runnable.sort(key=lambda case: case['case_key'] != resume)
    return runnable, blocked


def job_result(client, state, path, store, deadline, kind=None, payload=None):
    active = state.get('active')
    if active is None:
        # Persist before submission: an ambiguous network outcome never submits twice.
        active = {'kind': kind, 'payload': payload, 'submitted_at': datetime.now(TZ).isoformat()}
        state['active'] = active
        save(path, state)
        response = client.post('/api/' + ('source/sync' if kind == 'sync' else 'build'), json=payload)
        response.raise_for_status()
        active['job_id'] = response.json()['job_id']
        save(path, state)
    if not active.get('job_id'):
        raise RuntimeError('Submission outcome unknown; inspect server jobs before clearing active checkpoint')
    while True:
        job = store.job(active['job_id'])
        if job is None:
            raise RuntimeError('Saved job is missing; refusing to resubmit automatically')
        if job['status'] in TERMINAL:
            return job
        if datetime.now(TZ) >= deadline:
            return None
        time.sleep(min(10, max(.1, (deadline-datetime.now(TZ)).total_seconds())))


def finish_build(state, job):
    active = state['active']
    key, version = active['case_key'], active['version']
    result = job.get('payload', {})
    if result.get('paused'):
        state['resume_case'] = key
    elif job['status'] == 'completed' and not result.get('failed', 0) and not result.get('empty', 0):
        state['completed'][key] = version
        state['resume_case'] = None
    else:
        state['failures'][version] = state['failures'].get(version, 0) + 1
        state['resume_case'] = None
    state['active'] = None
    return result


def finish_sync_page(state, job):
    active = state['active']
    report = job['payload']['source_report']
    page_size = active['payload']['patient_limit']
    offset = active['payload']['patient_offset']
    if report.get('patient_offset') != offset:
        raise ValueError('Source sync response does not match the saved page offset')
    patients = report['patients']
    if type(patients) is not int or not 0 <= patients <= page_size:
        raise ValueError('Invalid source sync page patient count')
    skipped = Counter(state.get('source_skipped', {}))
    skipped.update(report.get('skipped', {}))
    state['source_skipped'] = dict(skipped)
    if patients < page_size:
        state.update(sync_date=state['sync_started_date'], sync_offset=0)
    else:
        state['sync_offset'] = offset + page_size
    state['active'] = None


def run(args):
    os.umask(0o077)
    settings = Settings.load()
    store = Store(settings)
    if args.inspect:
        cases = inventory(store, settings)
        state_path = args.output / 'progress.private.json'
        state = json.loads(state_path.read_text()) if state_path.exists() else {'completed': {}, 'failures': {}}
        pending, blocked = backlog(cases, state)
        print(json.dumps({'cases': len(cases), 'records': sum(c['records'] for c in cases),
              'remaining_cases': len(pending)+len(blocked), 'blocked_cases': len(blocked),
              'record_statuses': dict(sum((Counter(c['counts']) for c in cases), Counter()))}))
        return
    deadline = window(datetime.now(TZ), args.start_hour, args.end_hour)
    if deadline is None:
        print('OUTSIDE_WINDOW: no source sync or model work submitted', flush=True)
        return
    args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = (args.output / 'runner.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('ALREADY_RUNNING', flush=True)
        return
    path = args.output / 'progress.private.json'
    identity = digest([settings.source_db_host, settings.source_db_port, settings.source_db_name,
                       settings.source_table, settings.fingerprint(), VALIDATION_VERSION])
    state = json.loads(path.read_text()) if path.exists() else {
        'identity': identity, 'completed': {}, 'failures': {}, 'active': None, 'sync_offset': 0}
    if state['identity'] != identity:
        raise ValueError('Source/model identity changed; archive checkpoint before creating a new run')
    today = str(datetime.now(TZ).date())
    state.update(status='running', last_started_at=datetime.now(TZ).isoformat())
    save(path, state)
    client_args = {'base_url': args.url or f'http://{settings.host}:{settings.port}', 'timeout': 90, 'trust_env': False}
    processed_cases = processed_records = 0
    with httpx.Client(**client_args) as client:
        client.get('/api/healthz').raise_for_status()
        # Resolve an owned job before considering any new submissions, including across restarts.
        if state.get('active'):
            job = job_result(client, state, path, store, deadline)
            if job is None:
                return
            if state['active']['kind'] == 'build':
                finish_build(state, job)
            else:
                if job['status'] != 'completed':
                    state['active'] = None
                    save(path, state)
                    raise RuntimeError('Source sync job failed; retry on the next timer run')
                finish_sync_page(state, job)
            save(path, state)
        # Never pile nightly work behind an interactive or independently launched job.
        with store.connection() as connection:
            busy = connection.execute("SELECT COUNT(*) n FROM jobs WHERE status IN ('queued','running')").fetchone()['n']
        if busy:
            state['status'] = 'deferred_busy'
            save(path, state)
            print('DEFERRED_BUSY', flush=True)
            return
        if state.get('sync_date') != today:
            if state.get('sync_started_date') != today:
                state.update(sync_started_date=today, sync_offset=0, source_skipped={})
                save(path, state)
            while datetime.now(TZ) < deadline:
                if state['sync_offset'] > 6000:
                    raise RuntimeError('Source exceeded API pagination limit; extend limit before continuing')
                job = job_result(client, state, path, store, deadline, 'sync', {
                    'patient_limit': args.sync_page_size, 'patient_offset': state['sync_offset'], 'row_limit': 100000})
                if job is None:
                    return
                if job['status'] != 'completed':
                    state['active'] = None
                    save(path, state)
                    raise RuntimeError('Source synchronization failed')
                finish_sync_page(state, job)
                save(path, state)
                if state.get('sync_date') == today:
                    break
                print('SOURCE_SYNCED_PATIENTS', state['sync_offset'], flush=True)
            if state.get('sync_date') != today:
                return
        # Safe reuse also rebinds evidence to the new source snapshot; never matches only a quote.
        from clinical_matcher.reuse import reuse_unchanged_facts
        reused = reuse_unchanged_facts(store, settings, deadline)
        print('REUSED_UNCHANGED_FACTS', json.dumps(reused), flush=True)
        cases = inventory(store, settings)
        pending, blocked = backlog(cases, state)
        print('NIGHT_SCOPE', json.dumps({'cases': len(cases), 'remaining': len(pending), 'blocked': len(blocked)}), flush=True)
        for case in pending:
            if datetime.now(TZ) >= deadline or processed_cases >= args.max_cases or processed_records >= args.max_records:
                break
            payload = {'case_ids': [case['case_key']], 'reuse_partial': True, 'stop_at': deadline.isoformat()}
            # Attach case identity before the request so recovery cannot lose the vector-rebuild obligation.
            state['active'] = {'kind': 'build', 'payload': payload, 'case_key': case['case_key'],
                               'version': case['version'], 'submitted_at': datetime.now(TZ).isoformat()}
            save(path, state)
            response = client.post('/api/build', json=payload)
            response.raise_for_status()
            state['active']['job_id'] = response.json()['job_id']
            save(path, state)
            job = job_result(client, state, path, store, deadline)
            if job is None:
                break
            result = finish_build(state, job)
            save(path, state)
            if result.get('paused'):
                break
            processed_cases += 1
            processed_records += case['records']
            print('CASE_FINISHED', json.dumps({'cases_tonight': processed_cases, 'records_tonight': processed_records,
                  'job_status': job['status'], 'result': result}), flush=True)
        current = inventory(store, settings)
        remaining, blocked = backlog(current, state)
        counts = sum((Counter(case['counts']) for case in current), Counter())
        summary = {'finished_at': datetime.now(TZ).isoformat(), 'cases': len(current),
                   'records': sum(c['records'] for c in current), 'record_statuses': dict(counts),
                   'remaining_cases': len(remaining)+len(blocked), 'blocked_cases': len(blocked),
                   'cases_tonight': processed_cases, 'records_tonight': processed_records,
                   'source_skipped': state.get('source_skipped', {})}
        summary['status'] = ('waiting_next_window' if remaining or state.get('active') else
                             'needs_attention' if blocked or counts['failed'] else
                             'completed_with_partial' if counts['partial'] or summary['source_skipped'] else 'completed')
        state.update(status=summary['status'], last_summary=summary)
        save(path, state)
        save(args.output / 'summary.json', summary)
        print('NIGHT_FINISHED', json.dumps(summary), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('/data/.ce-nightly-backfill'))
    parser.add_argument('--url')
    parser.add_argument('--start-hour', type=int, default=2)
    parser.add_argument('--end-hour', type=int, default=4)
    parser.add_argument('--max-cases', type=int, default=100)
    parser.add_argument('--max-records', type=int, default=600)
    parser.add_argument('--sync-page-size', type=int, default=250)
    parser.add_argument('--inspect', action='store_true', help='Read-only coverage check, no API builds or source imports')
    args = parser.parse_args()
    if not 0 <= args.start_hour < args.end_hour <= 23:
        parser.error('Expected 0 <= start hour < end hour <= 23')
    if min(args.max_cases, args.max_records, args.sync_page_size) <= 0 or args.sync_page_size > 1000:
        parser.error('Limits must be positive; sync page size must be <= 1000')
    run(args)
