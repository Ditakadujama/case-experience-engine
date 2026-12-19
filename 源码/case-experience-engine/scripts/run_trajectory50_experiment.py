"""Independent 50-patient paired trajectory experiment.

Prior 20/100-case runs and the three-case development pilot are never modified.
Long stages are budget-limited so they can be resumed in separate chunks; the
experiment itself is terminal (no rerun to improve scores).
"""
import argparse
import asyncio
import json
import random
import sys
from datetime import datetime
from pathlib import Path
from time import monotonic

import httpx

import run_trajectory3_pilot as pilot
import run_eligible20_experiment as previous
from case_experience.adapters import MatcherClient
from case_experience.config import Settings
from case_experience.engine import current_input
from case_experience.matcher_retriever import MatcherRetriever
from case_experience.models import BuildRequest, Guard
from case_experience.provider import PROMPT_ROOT
from case_experience.summary_source import SummarySource, LIMITATIONS

base = previous.base
ROOT = previous.ROOT
SOURCE = ROOT / 'data/experiments/eligible20_20261011'
OLD100 = ROOT / 'data/experiments/eligible100_20261012/bank_800_broad/formal/manifest.json'
OUT = ROOT / 'data/experiments/trajectory50_20261012_v1'
PROTOCOL = ROOT / 'docs/experiments/trajectory50_protocol_20261012.md'
DEV_IDS = ('S002', 'S004', 'S007')
TARGET = 50
ATTEMPT_LIMIT = 150
SEED = 20261012
MATCHER_HOST = '127.0.0.1'
MATCHER_HOST_HEADER = 'localhost:8765'
ARMS = base.ARMS
TASK = pilot.TASK
IMPROVEMENT = pilot.IMPROVEMENT
RESET_FOLDER = None
ANNOTATE_PROMPT = pilot.ANNOTATE_PROMPT
# Second, recall-oriented pass: same complete record, different framing, so that
# omissions of one extraction do not silently become missing gold events.
ANNOTATE_PROMPT_B = '''你整理真实病程事件答案，不预测、不评价治疗建议。只读取所给的截断后来源文书。
隐藏文书已去重，每条quote必须是同一document_id正文中的连续原文。
本轮以提高召回为目标：凡截断后新出现、可核验的病程节点都列为候选，尤其不要漏掉
(a) 新的确诊或病因/病原明确；(b) 重要并发症、复发或新发生的器官损害；
(c) 决定性的恶化或恢复转折；(d) 重大脏器支持的升降阶（含撤机尝试与失败、重新升级、透析、回路更换）；
(e) 本院这一段结束时的病程结局（转出、转院、离院时仍存在的依赖或未恢复状态）。
已在CURRENT中明确的诊断、持续不变的既有状态、例行的支持参数微调和孤立化验波动不算新增。
入院记录/出院总结回述的截断前或外院事件不能记为本段新事件；"拟/建议/考虑"不是已执行或已确诊。
每条给实际事件日期(YYYY-MM-DD)、逐字引文、baseline_difference说明为什么是截断后新增。
最多25条候选，宁可多列可选节点也不要漏掉重大转折；不强凑数量。'''
DEADLINE = None

read = pilot.read
write = pilot.write
sha = previous.sha
digest = base.digest


class BudgetExhausted(RuntimeError):
    pass


class AnnotationWide(pilot.Annotation):
    """Auxiliary candidate schema: a rich record can legitimately yield more than
    twenty candidate nodes, and a rejected call would silently lose them."""
    events: list[pilot.GoldEvent] = __import__('pydantic').Field(max_length=40)


def code_hashes():
    return {**previous.code_hashes(), str(Path(__file__).resolve()): sha(Path(__file__))}


async def matcher_hook(request):
    # The sandbox reaches the host services through the gateway address; the
    # request line and Host semantics stay identical to the original environment.
    if request.url.host == MATCHER_HOST:
        request.headers['Host'] = MATCHER_HOST_HEADER


def client_for(settings):
    return httpx.AsyncClient(timeout=settings.http_timeout_seconds, trust_env=False,
                             event_hooks={'request': [matcher_hook]})


class TimedModels(pilot.PilotModels):
    async def structured(self, stage, prompt, payload, schema, trace, model, max_tokens=4200):
        if DEADLINE is not None and monotonic() > DEADLINE:
            raise BudgetExhausted('TIME_BUDGET_EXHAUSTED')
        return await super().structured(stage, prompt, payload, schema, trace, model, max_tokens)

    async def call(self, stage, payload, schema, trace, reasoner=False):
        if DEADLINE is not None and monotonic() > DEADLINE:
            raise BudgetExhausted('TIME_BUDGET_EXHAUSTED')
        return await super().call(stage, payload, schema, trace, reasoner=reasoner)


async def run_lanes(items, worker, lanes):
    """Shared queue so every lane stays busy; deterministic order of work items."""
    queue = asyncio.Queue()
    for item in items:
        queue.put_nowait(item)

    async def lane():
        while True:
            try:
                item = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                await worker(item)
            finally:
                queue.task_done()

    await asyncio.gather(*(lane() for _ in range(lanes)))


def freeze_inputs():
    """Frozen candidate pool: fixed order, prior cohorts removed, no outcome-based choice."""
    path = OUT / 'cohort_candidates.private.json'
    plan = read(SOURCE / 'selection_plan.private.json')
    old20 = {e['study_id'] for e in read(SOURCE / 'bank_800_broad/formal/manifest.json')['patients']}
    c100 = {e['study_id'] for e in read(OLD100)['patients']}
    previous_ids = old20 | c100 | set(DEV_IDS)
    pool = [e for e in plan['candidates'] if e['study_id'] not in previous_ids]
    value = {'source_plan_sha256': sha(SOURCE / 'selection_plan.private.json'),
             'previous_study_ids': sorted(previous_ids),
             'previous_manifest_sha256': sha(SOURCE / 'bank_800_broad/formal/manifest.json'),
             'previous_100_manifest_sha256': sha(OLD100),
             'dev_pilot_study_ids': list(DEV_IDS), 'target_patients': TARGET,
             'attempt_limit': ATTEMPT_LIMIT,
             'order': [e['study_id'] for e in pool],
             'pool': [{k: e.get(k) for k in ('study_id', 'patient_id', 'prepared_status', 'anchor_time',
                                             'target_date', 'source_hash', 'current_hash', 'prior_study_id')} for e in pool],
             'order_basis': 'selection_plan.private.json candidate order, prior cohorts removed, no outcome-based selection'}
    if path.exists():
        old = read(path)
        for key in ('order', 'pool', 'source_plan_sha256', 'previous_study_ids'):
            if old[key] != value[key]:
                raise ValueError('COHORT_FRAME_CHANGED')
        return old
    write(path, value)
    return value


def prepare(limit):
    frame = freeze_inputs()
    plan = {e['study_id']: e for e in read(SOURCE / 'selection_plan.private.json')['candidates']}
    manifest_path = OUT / 'prepare_manifest.json'
    manifest = read(manifest_path) if manifest_path.exists() else {'entries': [], 'rejected': []}
    done = {e['study_id'] for e in manifest['entries']} | {r['study_id'] for r in manifest['rejected']}
    old_frozen = read(SOURCE / 'bank_800_broad/formal/manifest.json')
    for entry in frame['pool'][:limit]:
        sid = entry['study_id']
        if sid in done:
            continue
        if entry['prepared_status'] != 'READY_FOR_SOURCE_REVIEW':
            manifest['rejected'].append({'study_id': sid, 'reason': entry['prepared_status']})
            write(manifest_path, manifest)
            continue
        raw = read(SOURCE / 'source_private' / f'{sid}.json')['medical_records']
        prepared = read(SOURCE / 'prepared' / f'{sid}.json')
        current = read(SOURCE / 'model_inputs' / f'{sid}.json')
        try:
            assert len({r['patient_id'] for r in raw}) == 1 and str(raw[0]['patient_id']) == entry['patient_id']
            assert entry['source_hash'] == digest(raw)
            docs = prepared['documents']
            future = [pilot.doc_payload(d) for d in docs if d['availability_proxy'] > current['anchor_time']]
            if not future:
                raise ValueError('NO_OBSERVED_FOLLOWUP')
            end = max(d['document_time'] for d in future)
            future = [d for d in future if d['document_time'] <= end]
            context, selection = pilot.full_context(current)
            request = BuildRequest(request_id='TRAJECTORY50_' + sid, query_patient_id=entry['patient_id'],
                                   query_anchor_time=current['anchor_time'], doctor_question=TASK,
                                   current_patient_key_context=context, fixed_knowledge=[],
                                   timeout_ms=Settings.load().timeout_ms, analysis_scope='retrospective_summary',
                                   experience_recall_mode='broad', excluded_patient_ids=old_frozen['request_excluded_patient_ids'])
            visible = [pilot.doc_payload(d) for d in current['documents']]
            write(OUT / 'model_inputs' / f'{sid}.json',
                  {'request': request.model_dump(mode='json'), 'selection': selection, 'documents': visible})
            discharge_dates = sorted({d['document_time'][:10] for d in future if d['title'] == '出院记录'})
            late_admission = [d['document_id'] for d in future
                              if '入院记录' in d['title'] and discharge_dates and d['document_time'][:10] > discharge_dates[0]]
            day_gaps = []
            days = sorted({d['document_time'][:10] for d in future})
            for left, right in zip(days, days[1:]):
                day_gaps.append((datetime.fromisoformat(right) - datetime.fromisoformat(left)).days)
            write(OUT / 'evaluator_only/source' / f'{sid}.json',
                  {'study_id': sid, 'field': entry.get('field'), 'anchor_time': current['anchor_time'],
                   'observation_end': end, 'observation_end_basis': 'latest document_time after anchor (local segment end)',
                   'terminal_document_id': max(future, key=lambda d: d['document_time'])['document_id'],
                   'terminal_is_discharge_record': any(d['document_time'] == end and d['title'] == '出院记录' for d in future),
                   'discharge_record_dates': discharge_dates, 'document_day_count': len(days),
                   'max_document_day_gap': max(day_gaps) if day_gaps else 0,
                   'late_admission_documents_after_first_discharge': late_admission,
                   'documents': future, 'baseline_documents': visible,
                   'prepared_sha256': sha(SOURCE / 'prepared' / f'{sid}.json'),
                   'raw_source_sha256': sha(SOURCE / 'source_private' / f'{sid}.json'),
                   'source_rows': len(raw), 'source_date_count': len({r['visit_date'] for r in raw}),
                   'scope': 'continuous_local_observation_not_proven_administrative_admission'})
            manifest['entries'].append({'study_id': sid, 'execution_order': None,
                                        'input_file_sha256': sha(OUT / 'model_inputs' / f'{sid}.json'),
                                        'source_file_sha256': sha(OUT / 'evaluator_only/source' / f'{sid}.json')})
        except Exception as exc:
            manifest['rejected'].append({'study_id': sid, 'reason': str(exc) if str(exc).isupper() else type(exc).__name__})
        write(manifest_path, manifest)
        print('PREPARED', sid, 'ok' if manifest['entries'] and manifest['entries'][-1]['study_id'] == sid else 'rejected', flush=True)
    print('PREPARE_TOTALS', len(manifest['entries']), len(manifest['rejected']), flush=True)


def history_selection(observations):
    return pilot.history_selection(observations)


async def build_history(models, http, sid, excluded, request_excluded):
    path = OUT / 'experience' / f'{sid}.json'
    if path.exists():
        return
    req = BuildRequest.model_validate(read(OUT / 'model_inputs' / f'{sid}.json')['request'])
    req = req.model_copy(update={'excluded_patient_ids': request_excluded})
    settings = models.s
    source = SummarySource(settings)
    trace = pilot.Trace(OUT / 'retrieval_traces', sid, settings)
    trace.diagnostics = {}
    retriever = MatcherRetriever(settings, MatcherClient(settings, http), source)
    print('HISTORY_START', sid, flush=True)
    candidates = await retriever.search(req, None, trace)
    units = []; selected = []; rejected = []; snapshots = []; past_states = []
    for case in candidates:
        if case.patient_id in excluded:
            raise ValueError('EXCLUDED_HISTORY')
        timeline, proof = await source.get_with_snapshot(case.patient_id)
        past, future = pilot.split(timeline, case.anchor_time, allow_retrospective=True)
        if pilot.snapshot_hash(past) != case.snapshot_hash:
            raise ValueError('HISTORY_SOURCE_CHANGED_AFTER_RECALL')
        before = [e for e in past if e.kind == 'observation']
        after = [e for e in future if e.kind == 'observation']
        if not before or not after:
            rejected.append({'case_id': case.case_id, 'reason': 'NO_BOUND_PAST_OR_FUTURE'}); continue
        trace.save('full_timeline_' + str(len(selected) + 1), timeline)
        alias = 'H' + str(len(selected) + 1)
        before_event = before[-1]
        candidate_past = {'case_id': alias, 'comparison_date': case.anchor_time.date().isoformat(),
                          'text': before_event.text, 'source_refs': [r.model_dump(mode='json') for r in before_event.source_refs]}
        new = []
        for i, e in enumerate(history_selection(after), 1):
            delta = (pilot.comparison_time(e).date() - case.anchor_time.date()).days
            unit = {'id': alias + '_E' + str(i), 'case_id': alias, 'relative_day': delta,
                    'event_date': pilot.comparison_time(e).date().isoformat(), 'text': e.text,
                    'source_refs': [r.model_dump(mode='json') for r in e.source_refs]}
            if len(json.dumps([candidate_past, *new, unit], ensure_ascii=False)) > settings.max_bundle_chars // 3:
                continue
            new.append(unit)
        if not new:
            rejected.append({'case_id': case.case_id, 'reason': 'FULL_EVENT_BUDGET'}); continue
        units.extend(new); past_states.append(candidate_past); selected.append(case.patient_id)
        snapshots.append({'alias': alias, 'patient_id': case.patient_id, 'snapshot': proof,
                          'anchor_time': case.anchor_time.isoformat(),
                          'full_timeline_hash': digest(timeline.model_dump(mode='json')),
                          'history_followup_days': max((pilot.comparison_time(e).date() - case.anchor_time.date()).days for e in after),
                          'included_event_dates': [u['event_date'] for u in new],
                          'omitted_future_event_count': len(after) - len(new)})
        if len(selected) == 3:
            break
    if len(selected) < 3:
        raise ValueError('FEWER_THAN_THREE_BOUND_HISTORY_PATIENTS')
    bundle = {'case_useful': True, 'history_states': past_states, 'case_evidence_units': units,
              'limitations': [*LIMITATIONS,
                              '沿用宽松词项召回，临床可比性未确认；本包扩展为有日期的历史后续时间抽样，不是完整原始住院记录。',
                              '每位最多六个日期位置的完整观测片段，省略不等于正常；不能从三位病例估计概率或推断因果。'],
              'comparability': 'UNCONFIRMED', 'method': 'trajectory3_temporal_excerpts_v1'}
    if len(json.dumps(bundle, ensure_ascii=False)) > settings.max_bundle_chars:
        raise ValueError('HISTORY_BUDGET')
    write(path, {'status': 'READY', 'bundle': bundle, 'snapshots': snapshots, 'source_patient_ids': selected,
                 'rejected': rejected, 'trace_path': str(trace.path), 'bundle_hash': digest(bundle), 'no_new_index': True})
    print('HISTORY_DONE', sid, 'units', len(units), 'max_days', max(u['relative_day'] for u in units), flush=True)


TRANSIENT = (ConnectionError, OSError, TimeoutError)


def transient_error(exc):
    """Infrastructure failures are retried; they are not qualification failures."""
    if isinstance(exc, TRANSIENT):
        return True
    name = type(exc).__name__
    return name in ('OperationalError', 'InterfaceError', 'ServiceError', 'ConnectError',
                    'ReadTimeout', 'ConnectTimeout', 'RemoteProtocolError', 'HTTPStatusError')


def cohort(state, frame):
    """First TARGET accepted candidates in the frozen order."""
    accepted = set(state['accepted'])
    ordered = [sid for sid in frame['order'] if sid in accepted]
    return ordered[:TARGET]


async def admit(budget_seconds):
    global DEADLINE
    frame = freeze_inputs()
    manifest = read(OUT / 'prepare_manifest.json')
    prepared = {e['study_id']: e for e in manifest['entries']}
    path = OUT / 'admission.json'
    state = read(path) if path.exists() else {'attempts': [], 'accepted': []}
    settled = {a['study_id'] for a in state['attempts'] if a['decision'] in ('ACCEPTED', 'REJECTED')}
    old_frozen = read(SOURCE / 'bank_800_broad/formal/manifest.json')
    plan = {e['study_id']: e for e in read(SOURCE / 'selection_plan.private.json')['candidates']}
    cohort_queries = [plan[sid]['patient_id'] for sid in frame['order'][:ATTEMPT_LIMIT] if sid in plan]
    request_excluded = sorted(set(old_frozen['request_excluded_patient_ids']) | set(cohort_queries))[:100]
    settings = Settings.load()
    DEADLINE = monotonic() + budget_seconds
    async with client_for(settings) as http:
        models = TimedModels(settings, http)
        for sid in frame['order']:
            if len(cohort(state, frame)) >= TARGET:
                break
            if sid not in prepared or sid in settled:
                continue
            if monotonic() > DEADLINE:
                print('ADMIT_BUDGET_REACHED', len(state['accepted']), flush=True)
                break
            try:
                await build_history(models, http, sid, set(old_frozen['all_excluded_patient_ids']), request_excluded)
            except BudgetExhausted:
                print('ADMIT_BUDGET_REACHED_MID', sid, flush=True); break
            except Exception as exc:
                transient = transient_error(exc)
                state['attempts'] = [a for a in state['attempts'] if a['study_id'] != sid]
                state['attempts'].append({'study_id': sid, 'decision': 'INFRA_ERROR' if transient else 'REJECTED',
                                          'reason': str(exc) if str(exc).isupper() else type(exc).__name__})
                if transient:
                    print('ADMIT_INFRA', sid, type(exc).__name__, flush=True)
                else:
                    print('ADMIT_REJECT', sid, state['attempts'][-1]['reason'], flush=True)
                write(path, state)
                continue
            state['attempts'].append({'study_id': sid, 'decision': 'ACCEPTED'})
            state['accepted'].append(sid)
            write(path, state)
            print('ADMIT_ACCEPT', sid, len(state['accepted']), flush=True)
    DEADLINE = None
    print('ADMIT_TOTAL', len(state['accepted']), 'COHORT', len(cohort(state, frame)), flush=True)


def annotation_batches(source, budget=120000):
    """Read the complete hidden record in as many calls as the input limit requires."""
    documents = pilot.unique_source_sentences(source['documents'])
    base = {'QUERY_ANCHOR_TIME': source['anchor_time'], 'CURRENT': source['baseline_documents'],
            'HIDDEN': [], 'OBSERVATION_END': source['observation_end'],
            'TERMINAL_DOCUMENT_ID': source['terminal_document_id'],
            'SOURCE_LIMITS': ['只观察本院段；转院不等于康复，也不代表外院最终结局。',
                              '正文明确旧日期的回述不能按文书日期计新增。',
                              '源表每日一行累计记录，重复正文只计一次。']}
    room = budget - len(json.dumps(base, ensure_ascii=False))
    if room < 20000:
        raise ValueError('ANNOTATION_BASELINE_TOO_LARGE')
    batches = []; current = []; size = 0
    for document in documents:
        piece = len(json.dumps(document, ensure_ascii=False))
        if current and size + piece > room:
            batches.append(current); current = []; size = 0
        current.append(document); size += piece
    if current:
        batches.append(current)
    return base, batches


async def annotate(budget_seconds, variant='a'):
    global DEADLINE
    state = read(OUT / 'admission.json')
    accepted = cohort(state, freeze_inputs())
    settings = Settings.load(); DEADLINE = monotonic() + budget_seconds
    folder = 'annotations' if variant == 'a' else 'annotations_b'
    prompt = ANNOTATE_PROMPT if variant == 'a' else ANNOTATE_PROMPT_B

    async def one(models, sid):
        path = OUT / 'evaluator_only' / folder / f'{sid}.json'
        source = read(OUT / 'evaluator_only/source' / f'{sid}.json')
        base, batches = annotation_batches(source)
        by_id = {d['document_id']: d for d in pilot.unique_source_sentences(source['documents'])}
        legacy = read(path) if path.exists() else None
        if RESET_FOLDER == folder or (legacy is not None and 'batches' not in legacy):
            legacy = None
        value = legacy if legacy is not None else {
            'study_id': sid, 'source_hash': digest(source),
            'source_document_ids': [d['document_id'] for d in source['documents']],
            'batch_plan': [{'index': i, 'document_ids': [d['document_id'] for d in b], 'documents': len(b)}
                           for i, b in enumerate(batches)],
            'batches': [{'index': i, 'status': 'PENDING',
                         'document_ids': [d['document_id'] for d in b]} for i, b in enumerate(batches)],
            'complete_hidden_record_covered': True}
        value['source_hash'] = digest(source)
        plan_ids = {b['index']: b['document_ids'] for b in value.get('batch_plan', [])}
        for position, row in enumerate(value['batches']):
            if 'document_ids' not in row:
                row['document_ids'] = plan_ids.get(row['index'], [d['document_id'] for d in batches[position]])
        # A batch whose output cannot fit the budget is split, never silently dropped.
        for row in list(value['batches']):
            if row['status'] != 'FAILED':
                continue
            ids = row.get('document_ids', [])
            if len(ids) >= 2 and row.get('splits', 0) < 4:
                mid = len(ids) // 2
                row['status'] = 'SPLIT'; row['splits'] = row.get('splits', 0) + 1
                value['batches'].extend([{'index': len(value['batches']), 'status': 'PENDING',
                                          'document_ids': ids[:mid], 'split_from': row['index']},
                                         {'index': len(value['batches']) + 1, 'status': 'PENDING',
                                          'document_ids': ids[mid:], 'split_from': row['index']}])
                value['split_repairs'] = value.get('split_repairs', 0) + 1
            elif row.get('attempts', 0) >= 3:
                # Terminal annotation gap: recorded, never presented as covered.
                row['status'] = 'ANNOTATION_GAP'
                value['annotation_gaps'] = value.get('annotation_gaps', []) + [
                    {'index': row['index'], 'document_ids': ids, 'error_note': row.get('error_note')}]
        for row in value['batches']:
            if row['status'].startswith('READY') or row['status'] == 'SPLIT':
                continue
            if monotonic() > DEADLINE:
                break
            documents = [by_id[i] for i in row['document_ids']]
            payload = {**base, 'HIDDEN': documents,
                       'BATCH': {'index': row['index'], 'total': len(value['batches']),
                                 'scope': '本批只包含所给文档，其余批次另有调用'}}
            trace = pilot.Trace(OUT / 'evaluator_only/traces', f"{sid}_source_only_{variant}_{row['index']}", settings)
            print('ANNOTATE_START', sid, row['index'], 'chars', len(json.dumps(payload, ensure_ascii=False)), flush=True)
            try:
                out = await models.structured('source_annotation', prompt, payload, AnnotationWide,
                                              trace, settings.planner_model, 6500)
                unbound = []
                for e in out.events:
                    try:
                        pilot.verify_citations(e.evidence, source['documents'])
                    except ValueError:
                        unbound.append(e.model_dump())
                # Candidates are auxiliary: an unbound quote is recorded, never
                # silently accepted, and every final quote is re-derived by the reviewer.
                row.update({'status': 'READY' if not unbound else 'READY_WITH_UNBOUND_QUOTES',
                            'events': out.model_dump()['events'],
                            'unbound_candidate_events': unbound,
                            'diagnostic_increment': out.diagnostic_increment, 'limitations': out.limitations,
                            'trace_path': str(trace.path), 'payload_hash': digest(payload)})
                print('ANNOTATE_DONE', sid, row['index'], len(out.events), 'unbound', len(unbound), flush=True)
            except BudgetExhausted:
                print('ANNOTATE_SKIPPED_BUDGET', sid, row['index'], flush=True); break
            except Exception as exc:
                row.update({'status': 'FAILED', 'error_type': type(exc).__name__,
                            'error_note': str(exc)[:300], 'trace_path': str(trace.path),
                            'attempts': row.get('attempts', 0) + 1})
                print('ANNOTATE_FAILED', sid, row['index'], type(exc).__name__, str(exc)[:120], flush=True)
            value['status'] = ('READY_FOR_MANUAL_SOURCE_REVIEW'
                               if all(r['status'].startswith('READY') or r['status'] in ('SPLIT', 'ANNOTATION_GAP')
                                      for r in value['batches']) else 'PARTIAL')
            write(path, value)

    async with client_for(settings) as http:
        models = TimedModels(settings, http)
        await run_lanes(accepted, lambda sid: one(models, sid), settings.concurrency)
    DEADLINE = None
    for sid in accepted:
        path = OUT / 'evaluator_only' / folder / f'{sid}.json'
        print('ANNOTATE_STATE', sid, read(path)['status'] if path.exists() else 'MISSING', flush=True)


def verify_review(sid):
    source = read(OUT / 'evaluator_only/source' / f'{sid}.json')
    review = read(OUT / 'evaluator_only/reviews' / f'{sid}.json')
    assert review['stage'] == 'source_only_before_predictions'
    assert review['source_hash'] == digest(source)
    assert review['reviewer'] == 'execution_agent_not_doctor'
    for e in review['events']:
        pilot.GoldEvent.model_validate({k: v for k, v in e.items() if k != 'id'})
        pilot.verify_citations(e['evidence'], source['documents'])
        assert source['anchor_time'][:10] < e['event_date'] <= source['observation_end'][:10]
    assert len({e['id'] for e in review['events']}) == len(review['events'])
    return review


def freeze():
    frame = freeze_inputs()
    state = read(OUT / 'admission.json'); accepted = cohort(state, frame)
    if len(accepted) != TARGET:
        raise ValueError(f'COHORT_NOT_FULL_{len(accepted)}')
    if (OUT / 'manifest.json').exists():
        assert_frozen(); return
    # Source labels are reviewed before ANY new forecast; retrieval saw visible input only.
    reviews = {sid: verify_review(sid) for sid in accepted}
    plan = {e['study_id']: e for e in read(SOURCE / 'selection_plan.private.json')['candidates']}
    old_frozen = read(SOURCE / 'bank_800_broad/formal/manifest.json')
    rng = random.Random(SEED)
    patients = []
    settings = Settings.load()
    for sid in accepted:
        entry = plan[sid]
        source = read(OUT / 'evaluator_only/source' / f'{sid}.json')
        experience = read(OUT / 'experience' / f'{sid}.json')
        assert experience['status'] == 'READY'
        for pid in experience['source_patient_ids']:
            assert pid not in set(old_frozen['all_excluded_patient_ids'])
        order = list(ARMS); rng.shuffle(order)
        patients.append({'study_id': sid, 'patient_id': entry['patient_id'], 'execution_order': order,
                         'anchor_time': source['anchor_time'], 'observation_end': source['observation_end'],
                         'experience_hash': experience['bundle_hash'],
                         'experience_source_patient_ids': experience['source_patient_ids'],
                         'history_followup_days': {s['alias']: s['history_followup_days'] for s in experience['snapshots']},
                         'history_omitted_future_events': {s['alias']: s['omitted_future_event_count'] for s in experience['snapshots']},
                         'request_hash': digest(read(OUT / 'model_inputs' / f'{sid}.json')['request'])})
    artifacts = {}
    for sid in accepted:
        for path in (OUT / 'model_inputs' / f'{sid}.json', OUT / 'evaluator_only/source' / f'{sid}.json',
                     OUT / 'evaluator_only/reviews' / f'{sid}.json', OUT / 'experience' / f'{sid}.json'):
            artifacts[str(path)] = sha(path)
    gold = {sid: reviews[sid]['events'] for sid in accepted}
    write(OUT / 'evaluator_only/gold.json', gold)
    write(OUT / 'gold.freeze.json', {'sha256': sha(OUT / 'evaluator_only/gold.json'), 'frozen_before_predictions': True})
    prompts = {'current': (PROMPT_ROOT / 'reasoner.txt').read_text(),
               'improved': (PROMPT_ROOT / 'reasoner.txt').read_text() + IMPROVEMENT}
    write(OUT / 'manifest.json', {
        'patients': patients, 'patient_count': len(patients), 'seed': SEED,
        'all_excluded_patient_ids': old_frozen['all_excluded_patient_ids'],
        'request_excluded_patient_ids': old_frozen['request_excluded_patient_ids'],
        'configuration': settings.public(), 'protocol_sha256': sha(PROTOCOL), 'code_hashes': code_hashes(),
        'bank_hash': previous.bank_hash(), 'artifact_hashes': artifacts,
        'gold_sha256': sha(OUT / 'evaluator_only/gold.json'),
        'prompts': prompts, 'annotation_prompt': ANNOTATE_PROMPT, 'judge_prompt': pilot.JUDGE_PROMPT,
        'forecast_schema': pilot.TrajectoryForecast.model_json_schema(),
        'selection_hash': digest(frame), 'admission_hash': digest(state),
        'cohort_frame_sha256': sha(OUT / 'cohort_candidates.private.json'),
        'label_review': {
            'candidate_passes': ['A: source_annotation over the complete hidden record in budget-sized batches',
                                 'B: recall-oriented second extraction over the same complete record'],
            'reviewer': 'execution_agent_not_doctor',
            'procedure': ['完整隐藏文书时间线 + 候选清单，按需调取单个文书原文逐条核对',
                          '程序强制每条引文为所绑原文的逐字连续子串',
                          '程序强制 (截断点日期, 观察终点] 内的实际事件日期',
                          '逐条核对是否只是截断前已明确状态或计划，并合并同一类反复发生的事件'],
            'known_limitations': ['候选由模型分块产生，漏提风险由两轮独立提取部分抵消，未做第三轮',
                                  '“重大支持/操作”口径在边界上有少量偏宽（如血管通路置管、腰椎穿刺被计入），'
                                  '会使真实事件分母略大、5条预算的可达召回上限略低，不影响同组间配对比较',
                                  '标注与核对由执行代理完成，不是医生评价'],
        },
        'environment': {'matcher_transport': 'gateway address with original Host semantics',
                        'matcher_library_binding': 'live /api/status + state DB bank_hash recomputation',
                        'source_db_transport': 'gateway address, same database',
                        'clinical_matcher_source_tree_available': False,
                        'budgeted_chunked_execution': True},
        'generation': {'temperature': 0, 'max_tokens': 4200, 'answer_timeout_ms': settings.answer_timeout_ms,
                       'max_input_chars': settings.max_input_chars, 'max_bundle_chars': settings.max_bundle_chars},
        'frozen_at': datetime.now().astimezone().isoformat()})


def assert_frozen():
    manifest = read(OUT / 'manifest.json')
    assert manifest['protocol_sha256'] == sha(PROTOCOL)
    assert manifest['code_hashes'] == code_hashes()
    assert manifest['configuration'] == Settings.load().public()
    for filename, value in manifest['artifact_hashes'].items():
        assert sha(Path(filename)) == value
    # Only the label-file hash is checked here; labels are never parsed in the prediction stage.
    assert sha(OUT / 'evaluator_only/gold.json') == manifest['gold_sha256']
    return manifest


async def run(budget_seconds):
    global DEADLINE
    manifest = assert_frozen()
    assert previous.bank_hash() == manifest['bank_hash']
    settings = Settings.load()
    DEADLINE = monotonic() + budget_seconds
    async with client_for(settings) as http:
        models = TimedModels(settings, http)
        pending = [(e, arm) for e in manifest['patients'] for arm in e['execution_order']
                   if not (OUT / 'predictions' / f"{e['study_id']}_{arm}.json").exists()]
        print('RUN_PENDING', len(pending), flush=True)
        async def one(entry, arm):
            sid = entry['study_id']
            req = BuildRequest.model_validate(read(OUT / 'model_inputs' / f'{sid}.json')['request'])
            experience = read(OUT / 'experience' / f'{sid}.json')
            path = OUT / 'predictions' / f'{sid}_{arm}.json'
            variant, enhanced = ARMS[arm]
            payload = {**current_input(req), 'FIXED_KNOWLEDGE': [],
                       'CURRENT_INPUT_PROVENANCE': 'original_documents_with_date_availability_proxy',
                       'OBSERVATION_END_RULE': '本院当前连续住院段结束，不知道实际终止日或结局'}
            if enhanced:
                payload['CASE_EXPERIENCE'] = experience['bundle']
            trace = pilot.Trace(OUT / 'prediction_traces', sid + '_' + arm, settings)
            trace.save('final_input', payload)
            result = {'study_id': sid, 'arm': arm, 'status': 'FAILED', 'prediction': None, 'corrected': False,
                      'input_hash': digest(payload),
                      'experience_hash': experience['bundle_hash'] if enhanced else None, 'trace_path': str(trace.path)}
            print('ANSWER_START', sid, arm, flush=True); started = monotonic()
            try:
                async with asyncio.timeout(settings.answer_timeout_ms / 1000):
                    prediction = await models.structured('trajectory_forecast', manifest['prompts'][variant], payload,
                                                         pilot.TrajectoryForecast, trace, settings.reasoner_model)
                    trace.save('draft', prediction)
                    guard = await models.call('guard', {**payload, 'DRAFT': prediction.model_dump_json()}, Guard, trace)
                    trace.save('guard', guard)
                    if not guard.passed():
                        result['corrected'] = True
                        prediction = await models.structured('trajectory_forecast', manifest['prompts'][variant],
                                                             {**payload, 'DRAFT': prediction.model_dump(), 'GUARD_ERRORS': guard.model_dump()},
                                                             pilot.TrajectoryForecast, trace, settings.reasoner_model)
                        guard = await models.call('guard', {**payload, 'DRAFT': prediction.model_dump_json()}, Guard, trace)
                        trace.save('guard_after_correction', guard)
                    result.update(status='READY' if guard.passed() else 'UNVERIFIED',
                                  prediction=prediction.model_dump() if guard.passed() else None)
            except BudgetExhausted:
                print('ANSWER_SKIPPED_BUDGET', sid, arm, flush=True); return
            except Exception as exc:
                result.update(status='TIMEOUT' if isinstance(exc, TimeoutError) else 'FAILED', error_type=type(exc).__name__)
            result['elapsed_seconds'] = round(monotonic() - started, 3)
            write(path, result)
            print('ANSWER_DONE', sid, arm, result['status'], flush=True)
        async def worker(item):
            if monotonic() > DEADLINE:
                return
            await one(*item)
        await run_lanes(pending, worker, settings.concurrency)
    DEADLINE = None
    assert previous.bank_hash() == manifest['bank_hash']
    assert_frozen()
    remaining = len([1 for e in manifest['patients'] for arm in e['execution_order']
                     if not (OUT / 'predictions' / f"{e['study_id']}_{arm}.json").exists()])
    print('RUN_REMAINING', remaining, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['frame', 'prepare', 'admit', 'annotate', 'annotate-b', 'freeze', 'run', 'status'])
    parser.add_argument('--limit', type=int, default=ATTEMPT_LIMIT)
    parser.add_argument('--budget-seconds', type=float, default=300)
    parser.add_argument('--reset', action='store_true')
    args = parser.parse_args()
    global RESET_FOLDER
    if args.reset:
        RESET_FOLDER = 'annotations' if args.stage == 'annotate' else 'annotations_b'
    if args.stage == 'frame':
        print(json.dumps(freeze_inputs()['order'][:60], ensure_ascii=False))
    elif args.stage == 'prepare':
        prepare(args.limit)
    elif args.stage == 'status':
        manifest = read(OUT / 'prepare_manifest.json') if (OUT / 'prepare_manifest.json').exists() else {'entries': [], 'rejected': []}
        state = read(OUT / 'admission.json') if (OUT / 'admission.json').exists() else {'accepted': [], 'attempts': []}
        preds = list((OUT / 'predictions').glob('*.json')) if (OUT / 'predictions').exists() else []
        print(json.dumps({'prepared': len(manifest['entries']), 'prepare_rejected': len(manifest['rejected']),
                          'accepted': len(state['accepted']), 'cohort': len(cohort(state, freeze_inputs())),
                          'admission_attempts': len(state['attempts']),
                          'infra_errors': [a['study_id'] for a in state['attempts'] if a['decision'] == 'INFRA_ERROR'],
                          'predictions': len(preds)}, ensure_ascii=False))
    elif args.stage == 'freeze':
        freeze()
    elif args.stage == 'annotate-b':
        asyncio.run(annotate(args.budget_seconds, 'b'))
    else:
        asyncio.run(globals()[args.stage](args.budget_seconds))


if __name__ == '__main__':
    main()
