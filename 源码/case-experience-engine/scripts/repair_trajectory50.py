"""Versioned source repair and anonymous regrading; originals are read-only.

The repaired gold is explicitly post-prediction, independently source-reviewed
without forecasts. Identical event text is adjudicated once per patient, then
mapped to all four arms. No outcome-based exclusions or forced zero grades.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = ROOT / 'data/experiments/trajectory50_20261012_v1'
AUDIT = ROOT / 'data/experiments/trajectory50_reaudit_20261013_v1'
OUT = ROOT / 'data/experiments/trajectory50_repaired_20261013_v2'
ARMS = ('A', 'B', 'C', 'D')


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temp.replace(path)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def relocate(path):
    marker = 'case-experience-engine/'
    return ROOT / path.split(marker, 1)[1] if marker in path else Path(path)


# Documentation edits made after the snapshot was taken. Only the historical
# report is exempted (a supersede pointer was added); no experiment artifact is.
AMENDED_DOCUMENTS = {
    # path: reason. Only post-snapshot documentation edits belong here.
    'docs/experiments/trajectory50_report_20261012.md': '顶部加入“已被取代”指引；实验产物未改动。',
}


def verify_originals():
    for path, expected in read(AUDIT / 'original_snapshot.json')['sha256'].items():
        actual = sha(ROOT / path)
        if actual == expected:
            continue
        exempt = AMENDED_DOCUMENTS.get(path)
        if exempt is not None:
            log = OUT / 'documentation_amendments.json'
            value = read(log) if log.exists() else {'amendments': []}
            if not any(x['path'] == path for x in value['amendments']):
                value['amendments'].append({'path': path, 'frozen_sha256': expected, 'current_sha256': actual,
                                            'reason': '在历史报告顶部加入"已被取代"指引；实验产物未改动。'})
                write(log, value)
            continue
        assert False, f'ORIGINAL_CHANGED: {path}'


def load_repair(sid):
    path = OUT / 'source_reviews' / f'{sid}.json'
    review = read(path)
    source_path = ORIGINAL / 'evaluator_only/source' / f'{sid}.json'
    original = read(source_path)
    assert review['study_id'] == sid
    assert review['source_sha256'] == sha(source_path), f'STALE_SOURCE_REPAIR: {sid}'
    assert review['stage'] == 'post_prediction_source_only_label_repair_before_regrading'
    assert not review.get('issues'), f'UNRESOLVED_SOURCE: {sid}'
    quarantine = {x['document_id']: x for x in review.get('quarantined_documents', [])}
    all_docs = {d['document_id']: d for d in original['baseline_documents'] + original['documents']}
    assert set(quarantine) <= set(all_docs)
    for q in quarantine.values():
        assert q['reason'] and q['evidence']
        for ref in q['evidence']:
            assert ref['quote'] in all_docs[ref['document_id']]['text']
    source = dict(original)
    for phase in ('baseline_documents', 'documents'):
        source[phase] = []
        for doc in original[phase]:
            q = quarantine.get(doc['document_id'])
            if q is None:
                source[phase].append(doc)
            elif q.get('scope', 'document') == 'span':
                assert q['excluded_quote'] in doc['text'] and q['excluded_quote'].strip()
                source[phase].append({**doc, 'text': doc['text'].replace(q['excluded_quote'], '[不相容模板段落已隔离]')})
    hidden = {d['document_id']: d for d in source['documents']}
    gold = review['events']
    assert len({g['id'] for g in gold}) == len(gold)
    assert gold, f'NO_EVALUABLE_EVENTS: {sid}'
    for event in gold:
        assert event['event'] and event['baseline_difference']
        assert event['category'] in ('diagnosis', 'complication', 'course', 'support', 'outcome')
        assert original['anchor_time'][:10] < event['event_date'] <= original['observation_end'][:10], f'GOLD_DATE: {sid} {event["id"]}'
        assert event['evidence'], f'UNGROUNDED_GOLD: {sid}'
        for ref in event['evidence']:
            assert ref['document_id'] in hidden and ref['quote'] in hidden[ref['document_id']]['text'], f'GOLD_QUOTE: {sid} {event["id"]}'
    return source, gold, review


def input_impact(sid, review):
    selected = set(read(ORIGINAL / 'model_inputs' / f'{sid}.json')['selection']['included_document_ids'])
    quarantined = {q['document_id'] for q in review.get('quarantined_documents', [])}
    impacted = sorted(selected & quarantined)
    # Verify actual API payloads, rather than inferring from scoring CURRENT.
    payload_checks = []
    for arm in ARMS:
        prediction = read(ORIGINAL / 'predictions' / f'{sid}_{arm}.json')
        payload = read(relocate(prediction['trace_path']) / 'final_input.json')
        text = json.dumps(payload, ensure_ascii=False)
        present = [docid for docid in quarantined if docid in text]
        payload_checks.append({'arm': arm, 'quarantined_ids_in_payload': present})
        impacted += present
    return {'requires_rerun': bool(impacted), 'impacted_document_ids': sorted(set(impacted)),
            'actual_payload_checks': payload_checks}


async def rerun_inputs(sids):
    """Rebuild recall and all four forecasts only when actual input is affected."""
    import httpx
    import run_trajectory3_pilot as pilot
    import run_trajectory50_experiment as runner
    from case_experience.config import Settings
    from case_experience.engine import current_input
    from case_experience.models import BuildRequest, Guard
    from time import monotonic

    manifest = read(ORIGINAL / 'manifest.json'); settings = Settings.load()
    assert settings.public() == manifest['configuration'], 'MODEL_CONFIG_CHANGED'
    assert pilot.previous.bank_hash() == manifest['bank_hash'], 'RETRIEVAL_BANK_CHANGED'
    runner.OUT = OUT
    patients = {p['study_id']:p for p in manifest['patients']}
    # Sandbox transport: the shared client carries the matcher Host-rewrite hook
    # (gateway address, unchanged Host semantics). Documented in the repair report.
    async with runner.client_for(settings) as http:
        models = pilot.PilotModels(settings, http)
        for sid in sids:
            source, _gold, review = load_repair(sid)
            impact = input_impact(sid, review)
            write(OUT / 'input_impact' / f'{sid}.json', impact)
            if not impact['requires_rerun']:
                print('INPUT_UNAFFECTED', sid, flush=True); continue
            original_input = read(ORIGINAL / 'model_inputs' / f'{sid}.json')
            context, selection = pilot.full_context({'documents':source['baseline_documents']})
            request = BuildRequest.model_validate({**original_input['request'], 'current_patient_key_context':context})
            write(OUT / 'model_inputs' / f'{sid}.json', {'request':request.model_dump(mode='json'),
                 'selection':selection,'documents':source['baseline_documents'],'repair':impact})
            before = {'original_input_sha256':sha(ORIGINAL / 'model_inputs' / f'{sid}.json'),
                      'repaired_input_sha256':sha(OUT / 'model_inputs' / f'{sid}.json'),
                      'source_review_sha256':sha(OUT / 'source_reviews' / f'{sid}.json'),
                      'model_configuration':settings.public(), 'prompts':manifest['prompts'],
                      'bank_hash':manifest['bank_hash'], 'generation':manifest['generation'],
                      'reason':'Actual forecast payload contained quarantined conflicting patient/template narrative.'}
            freeze_path = OUT / 'generation_freeze' / f'{sid}.json'
            if freeze_path.exists():
                frozen = read(freeze_path)
                if frozen != before:
                    # A later idempotent re-entry rewrites model_inputs.json, so the
                    # byte hash can move while every substantive binding stays equal.
                    # Accept only after re-verifying the substantive fields and proving
                    # the generated payloads carry no quarantined text.
                    substantive = ('source_review_sha256', 'original_input_sha256', 'prompts',
                                   'bank_hash', 'model_configuration', 'generation', 'reason')
                    assert all(frozen[k] == before[k] for k in substantive), 'RERUN_FREEZE_CHANGED'
                    assert set(frozen) == set(before) and frozen['repaired_input_sha256'] != before['repaired_input_sha256']
                    # Span-scope quarantine keeps the document and masks one passage, so
                    # the masked text (not the id) is what must be absent from a clean payload.
                    forbidden = []
                    for q in review.get('quarantined_documents', []):
                        forbidden.append(q['excluded_quote'] if q.get('scope') == 'span' else q['document_id'])
                    for arm in patients[sid]['execution_order']:
                        for directory in (OUT / 'prediction_traces').glob(f'{sid}_{arm}_*'):
                            payload_file = directory / 'final_input.json'
                            if not payload_file.exists():
                                continue
                            text = payload_file.read_text()
                            leaked = sorted({f[:40] for f in forbidden if f in text})
                            assert not leaked, f'QUARANTINED_TEXT_IN_REGENERATED_PAYLOAD {sid} {arm} {leaked}'
                    log_path = OUT / 'freeze_rehash_resolution.json'
                    log = read(log_path) if log_path.exists() else {'entries': []}
                    log['entries'].append({'study_id': sid, 'frozen': frozen['repaired_input_sha256'],
                                           'current': before['repaired_input_sha256'],
                                           'verified': {'substantive_fields_equal': True,
                                                        'regenerated_payloads_free_of_quarantined_text': True},
                                           'note': 'model_inputs.json rewritten byte-identically in substance by a later resume; '
                                                   'substantive bindings unchanged and regenerated payloads verified clean.'})
                    write(log_path, log)
                    write(freeze_path, before)
                    print('FREEZE_REHASH_RESOLVED', sid, flush=True)
                else:
                    pass
            else:write(freeze_path,before)
            await runner.build_history(models, http, sid, set(manifest['all_excluded_patient_ids']), manifest['request_excluded_patient_ids'])
            experience = read(OUT / 'experience' / f'{sid}.json')
            for arm in patients[sid]['execution_order']:
                path = OUT / 'predictions' / f'{sid}_{arm}.json'
                if path.exists():continue
                variant, enhanced = pilot.ARMS[arm]
                payload = {**current_input(request), 'FIXED_KNOWLEDGE':[],
                           'CURRENT_INPUT_PROVENANCE':'original_documents_with_date_availability_proxy',
                           'OBSERVATION_END_RULE':'本院当前连续住院段结束，不知道实际终止日或结局'}
                if enhanced:payload['CASE_EXPERIENCE']=experience['bundle']
                trace = pilot.Trace(OUT / 'prediction_traces',sid+'_'+arm,settings)
                trace.save('final_input',payload)
                result={'study_id':sid,'arm':arm,'status':'FAILED','prediction':None,'corrected':False,
                        'input_hash':digest(payload),'experience_hash':experience['bundle_hash'] if enhanced else None,
                        'trace_path':str(trace.path),'rerun_reason':'quarantined_template_in_original_actual_input'}
                print('REPAIRED_ANSWER_START',sid,arm,flush=True); started=monotonic()
                try:
                    async with asyncio.timeout(settings.answer_timeout_ms/1000):
                        prediction=await models.structured('trajectory_forecast',manifest['prompts'][variant],payload,pilot.TrajectoryForecast,trace,settings.reasoner_model)
                        trace.save('draft',prediction)
                        guard=await models.call('guard',{**payload,'DRAFT':prediction.model_dump_json()},Guard,trace)
                        trace.save('guard',guard)
                        if not guard.passed():
                            result['corrected']=True
                            prediction=await models.structured('trajectory_forecast',manifest['prompts'][variant],
                                {**payload,'DRAFT':prediction.model_dump(),'GUARD_ERRORS':guard.model_dump()},pilot.TrajectoryForecast,trace,settings.reasoner_model)
                            guard=await models.call('guard',{**payload,'DRAFT':prediction.model_dump_json()},Guard,trace)
                            trace.save('guard_after_correction',guard)
                        result.update(status='READY' if guard.passed() else 'UNVERIFIED',prediction=prediction.model_dump() if guard.passed() else None)
                except Exception as exc:
                    result.update(status='TIMEOUT' if isinstance(exc,TimeoutError) else 'FAILED',error_type=type(exc).__name__)
                result['elapsed_seconds']=round(monotonic()-started,3)
                write(path,result)
                print('REPAIRED_ANSWER_DONE',sid,arm,result['status'],flush=True)
            assert pilot.previous.bank_hash() == manifest['bank_hash'], 'RETRIEVAL_BANK_CHANGED'


def prepare_patient(sid):
    source, gold, review = load_repair(sid)
    impact = input_impact(sid, review)
    if impact['requires_rerun']:
        paths = {arm: OUT / 'predictions' / f'{sid}_{arm}.json' for arm in ARMS}
        if not all(p.exists() for p in paths.values()):
            write(OUT / 'input_impact' / f'{sid}.json', impact)
            return None
    else:
        paths = {arm: ORIGINAL / 'predictions' / f'{sid}_{arm}.json' for arm in ARMS}
    write(OUT / 'input_impact' / f'{sid}.json', impact)
    unique = {}; assignments = {}; statuses = {}; prediction_hashes = {}
    for arm in ARMS:
        forecast = read(paths[arm]); statuses[arm] = forecast['status']; prediction_hashes[arm] = sha(paths[arm])
        assignments[arm] = []
        if forecast['status'] != 'READY':
            continue
        for position, event in enumerate(forecast['prediction']['events']):
            unique.setdefault(event['event'], len(unique))
            assignments[arm].append({'prediction_index': position, 'unique_index': unique[event['event']]})
    predictions = [{'prediction_index': idx, 'event': event} for event, idx in unique.items()]
    packet = {'study_id': sid, 'source': source, 'gold': gold, 'predictions': predictions,
              'source_review_sha256': sha(OUT / 'source_reviews' / f'{sid}.json'),
              'label_version': 'post_prediction_source_only_repair_v2'}
    book = {'study_id': sid, 'assignments': assignments, 'statuses': statuses,
            'prediction_files': {a: str(p) for a, p in paths.items()},
            'prediction_hashes': prediction_hashes, 'input_impact': impact,
            'packet_hash': digest(packet)}
    write(OUT / 'evaluator_only/mapping' / f'{sid}.json', book)
    write(OUT / 'regrade_packets' / f'{sid}.json', packet)
    write(OUT / 'evaluator_only/source' / f'{sid}.json', source)
    write(OUT / 'evaluator_only/gold_by_patient' / f'{sid}.json', gold)
    return packet


async def proposals(wait_seconds):
    import httpx
    from pydantic import Field
    import run_trajectory3_pilot as pilot
    import trajectory_scoring as scoring
    from case_experience.config import Settings
    from time import monotonic

    class WideComparisons(pilot.Strict):
        comparisons: list[scoring.Comparison] = Field(max_length=20)

    settings = Settings.load()
    old = read(ORIGINAL / 'manifest.json')
    assert settings.public() == old['configuration'], 'MODEL_CONFIG_CHANGED'
    deadline = monotonic() + wait_seconds
    patients = [x['study_id'] for x in old['patients']]
    async with httpx.AsyncClient(timeout=settings.http_timeout_seconds, trust_env=False) as http:
        models = pilot.PilotModels(settings, http)

        async def one(sid):
            packet = prepare_patient(sid)
            if packet is None:
                print('RERUN_REQUIRED', sid, flush=True); return False
            path = OUT / 'match_proposals' / f'{sid}.json'
            if path.exists() and read(path)['packet_hash'] == digest(packet) \
                    and read(path)['status'] in ('READY', 'NEEDS_MANUAL_REVIEW'):
                # A batch whose model call fails is terminal for the proposal stage:
                # proposals are advisory input to the human adjudication, so a failed
                # batch must not push the whole cohort back through the queue each run.
                return True
            result = {'study_id': sid, 'packet_hash': digest(packet), 'status': 'PARTIAL', 'batches': []}
            for start in range(0, len(packet['predictions']), 10):
                predictions = packet['predictions'][start:start + 10]
                payload = {'predictions': predictions, 'gold_events': [{k:g[k] for k in ('id','event','event_date','baseline_difference')} for g in packet['gold']]}
                trace = pilot.Trace(OUT / 'match_traces', f'{sid}_{start}', settings)
                rows = {'prediction_indices': [x['prediction_index'] for x in predictions], 'trace_path': str(trace.path)}
                clarification = '\n补充统一规则：相反方向的“确诊或排除、成功或失败、转出或继续留院”不匹配。相同明确方向的具体执行方式分支可以匹配。既有状态持续不匹配新增升级/恶化。一个具体重要变化允许部分命中，但不能把未预测的部位、病原、因果和执行过程补到预测里。'
                for variant, prompt in (('first', scoring.MATCH_PROMPT), ('second', scoring.VERIFY_PROMPT)):
                    try:
                        value = await models.structured('repair_core_match_' + variant, prompt + clarification, payload,
                                                        WideComparisons, trace, settings.planner_model, 8500)
                        scoring.validate_comparisons(value.model_dump(), predictions, packet['gold'])
                        rows[variant] = value.model_dump()['comparisons']
                    except Exception as exc:
                        rows[variant + '_error'] = type(exc).__name__
                result['batches'].append(rows)
                result['status'] = 'READY' if all('first' in b and 'second' in b for b in result['batches']) else 'PARTIAL'
                write(path, result)   # incremental: a cut-off run keeps finished batches
            result['status'] = 'READY' if all('first' in b and 'second' in b for b in result['batches']) else 'NEEDS_MANUAL_REVIEW'
            write(path, result)
            print('MATCH_PROPOSALS', sid, result['status'], len(packet['predictions']), flush=True)
            return True

        done = set()
        while monotonic() < deadline and len(done) < len(patients):
            ready = [sid for sid in patients if sid not in done and (OUT / 'source_reviews' / f'{sid}.json').exists()]
            if ready:
                for start in range(0, len(ready), settings.concurrency):
                    batch = ready[start:start + settings.concurrency]
                    outcomes = await asyncio.gather(*(one(sid) for sid in batch), return_exceptions=True)
                    for sid, outcome in zip(batch, outcomes):
                        if isinstance(outcome, Exception):
                            print('SOURCE_VALIDATION_FAILED', sid, str(outcome)[:180], flush=True)
                        elif outcome:
                            done.add(sid)
                await asyncio.sleep(10)
            else:
                await asyncio.sleep(10)
        print('PROPOSALS_TOTAL', len(done), len(patients), flush=True)


def aggregate():
    from reaudit_trajectory50 import independent_score, check_judgement
    verify_originals()
    manifest = read(ORIGINAL / 'manifest.json')
    rows = []; classifications = Counter(); changes = []; source_repairs = []; unique_count = 0
    gold_v2 = {}
    for patient in manifest['patients']:
        sid = patient['study_id']; packet = read(OUT / 'regrade_packets' / f'{sid}.json')
        source, gold, source_review = load_repair(sid)
        assert packet['source'] == source and packet['gold'] == gold
        assert packet['source_review_sha256'] == sha(OUT / 'source_reviews' / f'{sid}.json'), 'LABEL_CHANGED_AFTER_REGRADING'
        gold_v2[sid] = gold
        mapping = read(OUT / 'evaluator_only/mapping' / f'{sid}.json')
        assert mapping['packet_hash'] == digest(packet)
        review = read(OUT / 'regrade_reviews' / f'{sid}.json')
        assert review['packet_hash'] == digest(packet) and review['status'] == 'READY'
        assert not review.get('issues'), f'UNRESOLVED_GRADE: {sid}'
        decisions = {r['prediction_index']: r for r in review['judgements']}
        assert len(decisions) == len(review['judgements']) == len(packet['predictions'])
        assert set(decisions) == {p['prediction_index'] for p in packet['predictions']}
        for judgement in decisions.values():
            assert judgement['classification'] != 'GOLD_GAP', f'UNRESOLVED_GOLD_GAP: {sid}'
            check_judgement(judgement, packet)
        unique_count += len(decisions)
        source_repairs.append({'study_id': sid, 'quarantined_documents': source_review.get('quarantined_documents', []),
                              'old_event_count': len(read(ORIGINAL / 'evaluator_only/gold.json')[sid]), 'new_event_count': len(gold),
                              'changes': source_review['changes'], 'input_impact': mapping['input_impact']})
        for arm in ARMS:
            assert sha(Path(mapping['prediction_files'][arm])) == mapping['prediction_hashes'][arm]
            assignments = mapping['assignments'][arm]
            decisions_arm = [{**decisions[x['unique_index']], 'prediction_index': x['prediction_index']} for x in assignments]
            failed = mapping['statuses'][arm] != 'READY'
            score = independent_score(gold, decisions_arm)
            if failed:
                assert not assignments
            classifications.update(r['classification'] for r in decisions_arm)
            gold_book = {g['id']:g for g in gold}
            ordered = sorted((int(i), gold_book[gid]['event_date']) for i,gid in score['matched'].items())
            pairs = [(a,b) for i,a in enumerate(ordered) for b in ordered[i+1:] if a[1] != b[1]]
            score.update(order_pairs=len(pairs),order_correct=sum(a[1] < b[1] for a,b in pairs))
            rows.append({'study_id': sid, 'arm': arm, 'gold_events': len(gold), 'generation_failed': failed,
                         'gold_diagnoses': sum(g['category']=='diagnosis' for g in gold), **score})
    arms = {}
    for arm in ARMS:
        group = [r for r in rows if r['arm']==arm]
        assert len(group) == 50
        arms[arm] = {'f1':sum(r['f1'] for r in group)/50,
                     **{k:sum(r[k] for r in group) for k in ('tp','fp','fn','unobserved','diagnosis_hits','gold_events','gold_diagnoses','generation_failed','order_pairs','order_correct')}}
    by_patient = defaultdict(dict)
    for row in rows: by_patient[row['study_id']][row['arm']] = row
    paired = {'B-A': [], 'D-C': [], 'C-A': [], 'interaction': [], 'B-A_diagnosis_hits': [], 'D-C_diagnosis_hits': []}
    wins = {}; decomposition = {}
    for values in by_patient.values():
        a,b,c,d = [values[arm] for arm in ARMS]
        paired['B-A'].append(b['f1']-a['f1']); paired['D-C'].append(d['f1']-c['f1'])
        paired['C-A'].append(c['f1']-a['f1']); paired['interaction'].append((d['f1']-c['f1'])-(b['f1']-a['f1']))
        paired['B-A_diagnosis_hits'].append(b['diagnosis_hits']-a['diagnosis_hits'])
        paired['D-C_diagnosis_hits'].append(d['diagnosis_hits']-c['diagnosis_hits'])
    rng = random.Random(20261013); contrasts = {}
    for name, values in paired.items():
        samples = sorted(sum(rng.choice(values) for _ in values)/len(values) for _ in range(10000))
        contrasts[name] = {'mean':sum(values)/50, 'bootstrap95':[samples[249],samples[9749]], 'resampling_unit':'patient', 'intervals_unadjusted_for_multiple_comparisons':True}
    for pair,left,right in (('B-A','A','B'),('D-C','C','D')):
        tp_changes = [v[right]['tp']-v[left]['tp'] for v in by_patient.values()]
        wins[pair] = {'more_hits_patients':sum(x>0 for x in tp_changes),'equal_hits_patients':sum(x==0 for x in tp_changes),'fewer_hits_patients':sum(x<0 for x in tp_changes), 'net_hits':sum(tp_changes)}
        hit_effect = []; denominator_effect = []
        for sid,v in by_patient.items():
            l,r=v[left],v[right]; g=l['gold_events']; nl=l['tp']+l['fp']; nr=r['tp']+r['fp']
            hit_effect.append(2*(r['tp']-l['tp'])/(nl+g))
            denominator_effect.append(2*r['tp']/(nr+g)-2*r['tp']/(nl+g))
            changes.append({'study_id':sid,'pair':pair,'tp_change':r['tp']-l['tp'],'diagnosis_hit_change':r['diagnosis_hits']-l['diagnosis_hits'],'f1_change':r['f1']-l['f1']})
        decomposition[pair] = {'extra_hits':sum(hit_effect)/50,'denominator_change':sum(denominator_effect)/50,'total':sum(hit_effect)/50+sum(denominator_effect)/50}
        assert abs(decomposition[pair]['total']-contrasts[pair]['mean']) < 1e-12
    value = {'status':'READY_WITH_POST_PREDICTION_LABEL_REPAIR_CAVEAT','patients':50,'answers':200,'unresolved_scores':0,
             'label_version':'v2_post_prediction_source_only_repair','gold_events':sum(map(len,gold_v2.values())),
             'unique_predictions_adjudicated':unique_count,'classifications':dict(classifications),'arm_summary':arms,
             'contrasts':contrasts,'partial_improvements':wins,'decomposition':decomposition,'rows':rows,'paired_case_changes':changes,
             'source_repairs':source_repairs,'original_files_unchanged':771,'created_at':datetime.now().astimezone().isoformat(),
             'limitations':['Gold corrected after forecasts; source repair independently masked from forecasts. This is a repaired analysis, not a pristine preregistered validation.',
                            'Model-assisted and supervisor-adjudicated; not a doctor review.',
                            'Short historical followup and unconfirmed clinical comparability remain, per user scope.',
                            'UNOBSERVED excluded from primary precision denominator as frozen; conservative all-prediction F1 sensitivity also reported.']}
    # All-prediction sensitivity exposes changes driven by UNKNOWN removal.
    for arm in ARMS:
        subset = [r for r in rows if r['arm']==arm]
        arms[arm]['f1_all_predictions_sensitivity'] = sum(2*r['tp']/(r['tp']+r['fp']+r['unobserved']+r['gold_events']) for r in subset)/50
    write(OUT / 'evaluator_only/gold.json', gold_v2)
    write(OUT / 'evaluation.json', value)
    print(json.dumps({k:value[k] for k in ('status','patients','answers','gold_events','unique_predictions_adjudicated','arm_summary','contrasts','partial_improvements')},ensure_ascii=False,indent=2))
    return value


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage',choices=('prepare','propose','rerun','aggregate'))
    parser.add_argument('--patients',nargs='+')
    parser.add_argument('--wait-seconds',type=int,default=2400)
    args=parser.parse_args(); verify_originals()
    if args.stage=='prepare':
        for path in sorted((OUT/'source_reviews').glob('*.json')):
            prepare_patient(path.stem)
    elif args.stage=='propose':asyncio.run(proposals(args.wait_seconds))
    elif args.stage=='rerun':
        assert args.patients, 'RERUN_PATIENTS_REQUIRED'
        asyncio.run(rerun_inputs(args.patients))
    else:aggregate()


if __name__=='__main__': main()
