"""Batch score a frozen trajectory experiment, including future 50-case runs.

Generation failures score zero; unresolved *grading* never scores zero or UNKNOWN.
"""
import argparse
import asyncio
import json
import random
from datetime import datetime
from pathlib import Path

import httpx

import run_trajectory3_pilot as pilot
import trajectory_scoring as scoring


def load_cases(experiment):
    manifest=pilot.read(experiment/'manifest.json')
    for filename, expected in manifest.get('artifact_hashes',{}).items():
        if pilot.previous.sha(Path(filename))!=expected:raise ValueError('FROZEN_SOURCE_CHANGED')
    if pilot.previous.sha(experiment/'evaluator_only/gold.json')!=manifest['gold_sha256']:
        raise ValueError('FROZEN_GOLD_CHANGED')
    gold=pilot.read(experiment/'evaluator_only/gold.json')
    cases={}; identities={}; keys=[]
    for entry in manifest['patients']:
        sid=entry['study_id']
        for arm in pilot.ARMS:keys.append((sid,arm))
    random.Random(20261013).shuffle(keys)
    for index,(sid,arm) in enumerate(keys,1):
        qid=f'Q{index:04d}'
        source_path=experiment/'evaluator_only/source'/f'{sid}.json'
        prediction_path=experiment/'predictions'/f'{sid}_{arm}.json'
        prediction=pilot.read(prediction_path)
        source=pilot.read(source_path)
        events=prediction['prediction']['events'] if prediction['status']=='READY' else []
        cases[qid]=dict(predictions=[dict(prediction_index=i,event=e['event'],category=e['category']) for i,e in enumerate(events)],
                        gold=gold[sid],source=source,generation_status=prediction['status'],
                        prediction_file_sha256=pilot.previous.sha(prediction_path),source_file_sha256=pilot.previous.sha(source_path))
        identities[qid]=dict(study_id=sid,arm=arm)
    return cases,identities


def freeze(experiment,out,cases,identities):
    expected=dict(experiment_dir=str(experiment.resolve()),configuration=pilot.Settings.load().public(),
            input_hashes={q:pilot.base.digest(c) for q,c in cases.items()},
            code_hashes={**pilot.code_hashes(),**{str(p):pilot.previous.sha(p) for p in (Path(__file__).resolve(),Path(scoring.__file__).resolve())}},
            prompts=dict(match=scoring.MATCH_PROMPT,verify=scoring.VERIFY_PROMPT,classify=scoring.CLASSIFY_PROMPT,source_verify=scoring.SOURCE_VERIFY_PROMPT))
    path=out/'manifest.json'
    if path.exists():
        existing=pilot.read(path)
        if any(existing[k]!=v for k,v in expected.items()):raise ValueError('SCORING_RUN_CHANGED_USE_NEW_OUTPUT_DIR')
        if pilot.read(out/'evaluator_only/blind_map.json')!=identities:raise ValueError('BLIND_MAP_CHANGED')
    else:
        pilot.write(out/'manifest.json',{**expected,'frozen_at':datetime.now().astimezone().isoformat()})
        pilot.write(out/'evaluator_only/blind_map.json',identities)


async def run(experiment,out):
    cases,identities=load_cases(experiment);freeze(experiment,out,cases,identities)
    settings=pilot.Settings.load();limit=asyncio.Semaphore(3)
    async with httpx.AsyncClient(timeout=settings.http_timeout_seconds,trust_env=False) as http:
        models=pilot.PilotModels(settings,http)
        async def one(qid,case):
            async with limit:
                path=out/'results'/f'{qid}.json'
                if path.exists():return
                if case['generation_status']!='READY':
                    pilot.write(path,dict(status='GENERATION_FAILED',judgements=[],review_holds=[],generation_status=case['generation_status'],input_hash=pilot.base.digest(case)))
                    return
                trace=pilot.Trace(out/'traces',qid,settings)
                print('SCORE_START',qid,flush=True)
                try:
                    async with asyncio.timeout(600):
                        result=await scoring.score_anonymous(models,trace,case['predictions'],case['gold'],case['source'])
                except Exception as exc:
                    code=str(exc) if isinstance(exc,ValueError) and str(exc).replace('_','').isalnum() else None
                    result=dict(status='NEEDS_REVIEW',judgements=[],review_holds=[dict(reason='VALIDATION_OR_CALL_FAILED',error_type=type(exc).__name__,error_code=code)])
                result.update(input_hash=pilot.base.digest(case),trace_path=str(trace.path))
                pilot.write(path,result);print('SCORE_DONE',qid,result['status'],flush=True)
        await asyncio.gather(*(one(q,c) for q,c in cases.items()))
    freeze(experiment,out,cases,identities)


def checked_review(out,qid,case,result):
    path=out/'evaluator_only/reviews'/f'{qid}.json'
    if not path.exists():return None
    review=pilot.read(path)
    if not review.get('reviewer') or not review.get('reason') or review['result_sha256']!=pilot.previous.sha(out/'results'/f'{qid}.json'):
        raise ValueError('UNBOUND_OR_UNEXPLAINED_REVIEW')
    rows=review['judgements'];scoring.index_rows(rows,[p['prediction_index'] for p in case['predictions']])
    ids={g['id'] for g in case['gold']}
    for row in rows:
        pilot.Judgement.model_validate(row)
        if not set(row['gold_event_ids'])<=ids:raise ValueError('REVIEW_UNKNOWN_GOLD_ID')
        if row['classification']=='MATCH':
            pilot.verify_citations(row['evidence'],case['source']['documents'])
            if scoring.contradictory_match_reason(row['reason']):raise ValueError('REVIEW_MATCH_REASON_CONTRADICTS_MATCH')
        else:
            scoring.validate_nonmatches(dict(judgements=[{k:v for k,v in row.items() if k!='gold_event_ids'}]),[row['prediction_index']],case['source'])
        if row['classification']=='GOLD_GAP':return None
    return dict(status='READY',judgements=rows,review_holds=[],adjudicated=True)


def report(experiment,out):
    cases,identities=load_cases(experiment);freeze(experiment,out,cases,identities)
    rows=[];pending=[];queue=[]
    for qid,case in cases.items():
        result_path=out/'results'/f'{qid}.json'
        if not result_path.exists():
            pending.append(dict(blind_id=qid,reason='NOT_RUN'));continue
        result=pilot.read(result_path)
        if result.get('input_hash')!=pilot.base.digest(case):raise ValueError('GRADING_RESULT_BOUND_TO_DIFFERENT_INPUT')
        if result['status']=='GENERATION_FAILED':
            if case['generation_status']=='READY':raise ValueError('VALID_FORECAST_CANNOT_BE_MARKED_GENERATION_FAILED')
            value=pilot.score(case['gold'],[],case['generation_status'])
        else:
            if result['status']!='READY':
                review=checked_review(out,qid,case,result)
                if review is None:
                    pending.append(dict(blind_id=qid,reason='NEEDS_REVIEW',holds=result['review_holds']))
                    queue.append(dict(blind_id=qid,result_sha256=pilot.previous.sha(result_path),predictions=case['predictions'],
                                      gold_events=case['gold'],automatic_judgements=result['judgements'],review_holds=result['review_holds']))
                    continue
                result=review
            scoring.index_rows(result['judgements'],[p['prediction_index'] for p in case['predictions']])
            ids={g['id'] for g in case['gold']}
            for row in result['judgements']:
                pilot.Judgement.model_validate(row)
                if not set(row['gold_event_ids'])<=ids:raise ValueError('GRADING_UNKNOWN_GOLD_ID')
                if row['classification']=='GOLD_GAP':raise ValueError('SOURCE_LABEL_GAP_CANNOT_BE_AUTO_READY')
                if row['classification']=='MATCH':
                    pilot.verify_citations(row['evidence'],case['source']['documents'])
                else:
                    scoring.validate_nonmatches(dict(judgements=[{k:v for k,v in row.items() if k!='gold_event_ids'}]),[row['prediction_index']],case['source'])
            value=scoring.score_checked(case['gold'],result)
        rows.append(dict(blind_id=qid,**identities[qid],generation_status=case['generation_status'],**value))
    report=dict(status='NEEDS_REVIEW' if pending else 'READY',attempted_patients=len({i['study_id'] for i in identities.values()}),
                attempted_answers=len(cases),resolved_answers=len(rows),pending_answers=len(pending),pending=pending,rows=rows,
                metric='patient_equal_weight_key_event_F1',arm_summary=None,
                limitations=['一致判断仍可能有相关错误，正式运行需抽样来源审核。','无法核验从精确率分母排除，必须同时报告命中数和无法核验数。'])
    if not pending:
        report['arm_summary']={arm:dict(f1=sum(r['f1'] for r in rows if r['arm']==arm)/report['attempted_patients'],
                   **{field:sum(r[field] for r in rows if r['arm']==arm) for field in ('tp','fp','fn','unobserved')}) for arm in pilot.ARMS}
    pilot.write(out/'evaluator_only/review_queue.json',queue)
    pilot.write(out/'evaluation.json',report)
    print(json.dumps({k:report[k] for k in ('status','attempted_patients','attempted_answers','resolved_answers','pending_answers','arm_summary')},ensure_ascii=False))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage',choices=['run','report'])
    parser.add_argument('--experiment-dir',type=Path,required=True)
    parser.add_argument('--output-dir',type=Path,required=True)
    args=parser.parse_args()
    if args.experiment_dir.resolve()==args.output_dir.resolve():raise ValueError('SCORING_OUTPUT_MUST_BE_SEPARATE')
    if args.stage=='run':asyncio.run(run(args.experiment_dir,args.output_dir))
    else:report(args.experiment_dir,args.output_dir)

if __name__=='__main__':main()
