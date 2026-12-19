"""Independent 100-patient replication without modifying the frozen 20-patient run."""
import argparse
import asyncio
import json
import os
import random
import shutil
from datetime import datetime
from pathlib import Path

import httpx
import run_eligible20_experiment as exp
from case_experience.engine import current_input
from case_experience.models import BuildRequest

base = exp.base
ROOT = exp.ROOT
ORIGINAL = ROOT / 'data/experiments/eligible20_20261011'
OUT = ROOT / 'data/experiments/eligible100_20261012'
RUN = OUT / 'bank_800_broad'
FORMAL = RUN / 'formal'
PROTOCOL = ROOT / 'docs/experiments/eligible100_protocol_20261012.md'
COUNT = 100
original_code_hashes = exp.code_hashes


def code_hashes():
    return {**original_code_hashes(), str(Path(__file__).resolve()): exp.sha(Path(__file__))}


def bind():
    exp.OUT = OUT
    exp.BROAD_PROTOCOL = PROTOCOL
    exp.bank_folder = lambda target, recall_mode='broad': RUN
    exp.code_hashes = code_hashes


def target_documents(entry):
    hidden = base.read(OUT / 'evaluator_only/records' / f"{entry['study_id']}.json")
    return [d for d in hidden['window_documents'] if d['document_time'][:10] == entry['target_date'] and d['availability_proxy'][:10] == entry['target_date']]


def reduced(documents):
    return [{k:d[k] for k in ('document_id','document_time','availability_proxy','category','title','text')} for d in documents]


def prepare():
    if (OUT / 'selection_plan.private.json').exists():
        return
    old = base.read(ORIGINAL / 'bank_800_broad/formal/manifest.json')
    original_plan = base.read(ORIGINAL / 'selection_plan.private.json')
    previous = {e['study_id'] for e in old['patients']}
    plan = {**original_plan, 'candidates':[e for e in original_plan['candidates'] if e['study_id'] not in previous],
            'previous_formal_study_ids':sorted(previous), 'previous_manifest_sha256':exp.sha(ORIGINAL / 'bank_800_broad/formal/manifest.json'),
            'source_inventory_sha256':exp.sha(ORIGINAL / 'selection_plan.private.json'), 'target_patients':COUNT}
    base.save(OUT / 'selection_plan.private.json', plan)
    for name in ('model_inputs','prepared'):
        (OUT / name).symlink_to(ORIGINAL / name, target_is_directory=True)
    (OUT / 'evaluator_only').mkdir(exist_ok=True, mode=0o700)
    (OUT / 'evaluator_only/records').symlink_to(ORIGINAL / 'evaluator_only/records', target_is_directory=True)
    (OUT / 'evaluator_only/labels').mkdir(mode=0o700)
    copied = []
    for entry in plan['candidates']:
        name = f"{entry['study_id']}.json"
        original = ORIGINAL / 'evaluator_only/labels' / name
        if original.exists():
            dest = OUT / 'evaluator_only/labels' / name
            shutil.copyfile(original,dest);dest.chmod(0o600)
            copied.append({'study_id':entry['study_id'],'source_path':str(original),'source_sha256':exp.sha(original),'copied_sha256':exp.sha(dest)})
    base.save(OUT / 'copied_source_labels.json', {'files':copied,'scope':'preserved original annotations, including failed/unknown; no forecasts copied'})
    print('PREPARED_NEW_CANDIDATES',len(plan['candidates']),flush=True)


async def freeze():
    path = RUN / 'screening.freeze.json'
    if path.exists():
        value = base.read(path)
        assert value['code_hashes'] == code_hashes()
        assert value['bank_hash'] == exp.bank_hash()
        assert value['protocol_hash'] == exp.sha(PROTOCOL)
        return value
    old = base.read(ORIGINAL / 'bank_800_broad/formal/manifest.json')
    settings = exp.Settings.load()
    assert settings.public() == old['configuration']
    assert exp.bank_hash() == old['bank_hash']
    async with httpx.AsyncClient(timeout=60,trust_env=False) as http:
        coverage = (await http.get('http://127.0.0.1:8765/api/experience-status')).json()
        status = (await http.get('http://127.0.0.1:8765/api/status')).json()
    assert coverage['cases_with_facts'] == 805 and coverage['query_indexing'] is False
    assert not any(j['status'] in ('running','queued') and j['kind'] in ('build','sync') for j in status['jobs'])
    plan = base.read(OUT / 'selection_plan.private.json')
    assert not {e['patient_id'] for e in plan['candidates']} & {e['patient_id'] for e in status['cases'] if e['ready']+e['partial']}
    value = {**old,'patients':[], 'code_hashes':code_hashes(),'protocol_hash':exp.sha(PROTOCOL),
             'inventory_hash':base.digest(plan),'coverage':coverage,'target_patients':COUNT,'frozen_at':datetime.now().astimezone().isoformat(),
             'previous_formal_manifest_sha256':plan['previous_manifest_sha256'],'previous_formal_excluded':plan['previous_formal_study_ids'],
             'independent_replication':True}
    for key in ('selection_hash','source_audit_hash'):
        value.pop(key,None)
    base.save(path,value)
    return value


def review_path(sid):
    return OUT / 'evaluator_only/source_reviews' / f'{sid}.json'


def verify_review(entry,review):
    docs = target_documents(entry)
    annotation_path = OUT / 'evaluator_only/labels' / f"{entry['study_id']}.json"
    assert review['study_id'] == entry['study_id'] and review['target_date'] == entry['target_date']
    assert review['target_documents_hash'] == base.digest(docs)
    assert review['source_hash'] == base.digest(reduced(docs))
    assert review['annotation_sha256'] == exp.sha(annotation_path)
    assert sorted(review['full_target_documents_read']) == sorted(d['document_id'] for d in docs)
    assert review['stage'] == 'source_only_before_formal_predictions'
    assert review['reviewer'] == 'execution_agent_source_evidence_review_not_doctor'
    labels = exp.Labels.model_validate(review['verified_labels'])
    exp.verify_labels(labels,docs,entry['target_date'])
    return sum(v['label']!='UNKNOWN' for v in labels.model_dump(mode='json').values())


def reuse_reviews():
    index = base.read(ORIGINAL / 'evaluator_only/manual_precheck_index.json')
    by_id = {e['study_id']:e for e in base.read(OUT / 'selection_plan.private.json')['candidates']}
    count = 0
    for pre in index['prechecks']:
        sid = pre['study_id']
        if sid not in by_id or review_path(sid).exists():continue
        entry = by_id[sid]
        docs = target_documents(entry)
        annotation = OUT / 'evaluator_only/labels' / f'{sid}.json'
        if not annotation.exists():continue
        original = base.read(Path(pre['audit_path']))
        assert exp.sha(Path(pre['audit_path'])) == pre['audit_hash']
        assert exp.sha(annotation) == pre['annotation_hash'] == original['original_label_hash']
        assert base.digest(docs) == original['target_documents_hash']
        assert base.digest(reduced(docs)) == original['source_hash']
        assert base.read(annotation)['labels'] == original['verified_labels']
        value = {'study_id':sid,'target_date':entry['target_date'],'source_hash':base.digest(reduced(docs)),
                 'target_documents_hash':base.digest(docs),'annotation_sha256':exp.sha(annotation),
                 'full_target_documents_read':[d['document_id'] for d in docs],'verified_labels':original['verified_labels'],
                 'review_notes':original['review_notes'],'source_warnings':original.get('source_warnings',[]),
                 'stage':'source_only_before_formal_predictions','reviewer':'execution_agent_source_evidence_review_not_doctor',
                 'reused_source_audit_path':pre['audit_path'],'reused_source_audit_sha256':pre['audit_hash'],
                 'reviewed_at':datetime.now().astimezone().isoformat()}
        verify_review(entry,value);base.save(review_path(sid),value);count += 1
    print('REUSED_SOURCE_ONLY_REVIEWS',count,flush=True)


async def screen():
    frozen = await freeze();plan = base.read(OUT / 'selection_plan.private.json')
    settings = exp.Settings.load();selected=[];processed=[]
    async with httpx.AsyncClient(timeout=settings.http_timeout_seconds,trust_env=False) as http:
        models = exp.SourceModels(settings,http)
        for entry in plan['candidates']:
            sid = entry['study_id']
            if entry['prepared_status'] != 'READY_FOR_SOURCE_REVIEW':
                processed.append({'study_id':sid,'status':entry['prepared_status']});continue
            annotation = await exp.annotate(entry,models,settings)
            if annotation['status']!='SOURCE_CHECKED' or not annotation['eligible']:
                processed.append({'study_id':sid,'status':'NO_SCORABLE_SOURCE_LABEL'});continue
            if review_path(sid).exists() and not verify_review(entry,base.read(review_path(sid))):
                processed.append({'study_id':sid,'status':'NO_SCORABLE_LABEL_AFTER_SOURCE_REVIEW'});continue
            req = BuildRequest(request_id=f'BROAD100_{sid}',query_patient_id=entry['patient_id'],query_anchor_time=entry['anchor_time'],
                doctor_question=base.TASK+'\n目标日：'+entry['target_date'],current_patient_key_context=entry['context'],fixed_knowledge=[],
                timeout_ms=settings.timeout_ms,analysis_scope='retrospective_summary',excluded_patient_ids=frozen['request_excluded_patient_ids'],experience_recall_mode='broad')
            path = RUN / 'screening' / f'{sid}_experience.json'
            if path.exists():response=base.read(path)
            else:
                print('SCREEN_START',sid,flush=True)
                r=await http.post('http://127.0.0.1:8776/case-experience/v1/build',json=req.model_dump(mode='json'));r.raise_for_status()
                response=r.json();base.save(path,response)
                print('SCREEN_DONE',sid,response['status'],flush=True)
            if response['status']=='READY' and response['case_useful']:
                exp.verify_selected_pack(response,set(frozen['all_excluded_patient_ids']),'broad')
                selected.append({'study_id':sid,'target_date':entry['target_date'],'request':req.model_dump(mode='json'),
                    'experience_path':str(path),'experience_hash':base.digest(response['case_experience_bundle']),
                    'current_input_hash':base.digest(current_input(req)),'current_source_hash':entry['current_hash']})
            processed.append({'study_id':sid,'status':response['status'],'case_useful':response['case_useful']})
            base.save(RUN / 'selection_progress.json',{'selected':selected,'processed':processed,'manual_source_audit_pending':True})
            if len(selected)==COUNT:
                assert exp.bank_hash()==frozen['bank_hash'] and code_hashes()==frozen['code_hashes']
                base.save(RUN/'selection_ready_for_source_audit.json',{'selected':selected,'processed':processed,'manual_source_audit_pending':True})
                print('ONE_HUNDRED_PACKS_READY_FOR_SOURCE_AUDIT',flush=True);return
    base.save(RUN/'selection_progress.json',{'selected':selected,'processed':processed,'manual_source_audit_pending':True})
    raise RuntimeError(f'EXHAUSTED_FIXED_CANDIDATES_WITH_{len(selected)}_OF_100')


def freeze_formal():
    assert not list((FORMAL/'traces').glob('S???_[ABCD]_*'))
    frozen=base.read(RUN/'screening.freeze.json');selection=base.read(RUN/'selection_ready_for_source_audit.json')
    assert len(selection['selected'])==COUNT
    assert frozen['code_hashes']==code_hashes() and frozen['bank_hash']==exp.bank_hash() and frozen['protocol_hash']==exp.sha(PROTOCOL)
    plan={e['study_id']:e for e in base.read(OUT/'selection_plan.private.json')['candidates']}
    gold={};checks=[];entries=[];rng=random.Random(20261012)
    for selected in selection['selected']:
        sid=selected['study_id'];entry=plan[sid];review=base.read(review_path(sid));known=verify_review(entry,review);assert known>0
        response=base.read(Path(selected['experience_path']));cited=exp.verify_selected_pack(response,set(frozen['all_excluded_patient_ids']),'broad')
        assert base.digest(response['case_experience_bundle'])==selected['experience_hash']
        gold[sid]=review['verified_labels'];order=list(base.ARMS);rng.shuffle(order);entries.append({**selected,'execution_order':order})
        checks.append({'study_id':sid,'known_items':known,'source_review_path':str(review_path(sid)),'source_review_sha256':exp.sha(review_path(sid)),
                       'annotation_sha256':review['annotation_sha256'],'target_documents_hash':review['target_documents_hash'],'actually_cited_history_patients':len(cited)})
        base.save(FORMAL/f'{sid}_experience.json',response)
    audit={'passed':True,'scope':'all_100_full_target_day_documents_and_source_labels_reviewed_before_forecasts','checks':checks,
           'verified_labels':gold,'total_known_items':sum(x['known_items'] for x in checks),'selection_hash':base.digest(selection),
           'reviewer':'execution_agent_source_evidence_review_not_doctor','created_at':datetime.now().astimezone().isoformat()}
    base.save(RUN/'source_label_audit.json',audit)
    manifest={**frozen,'patients':entries,'selection_hash':base.digest(selection),'source_audit_hash':base.digest(audit),
              'scope':'independent_100_patient_conditional_on_broad_cited_history'}
    if (FORMAL/'manifest.json').exists():raise ValueError('FORMAL_ALREADY_FROZEN')
    base.save(FORMAL/'manifest.json',manifest);base.save(FORMAL/'evaluator_only/gold.json',gold)
    base.save(FORMAL/'gold.freeze.json',{'gold_hash':base.digest(gold),'protocol_hash':manifest['protocol_hash']})
    print('FORMAL_FROZEN_100_PATIENTS_400_ARMS',flush=True)


def evaluate():
    exp.evaluate(800,'broad')
    value=base.read(FORMAL/'evaluation.json');value['scope']='independent_100_patient_conditional_replication_not_general_coverage';value['target_patients']=COUNT
    base.save(FORMAL/'evaluation.json',value)
    print(json.dumps({k:v for k,v in value.items() if k not in ('patients','item_changes')},ensure_ascii=False))


if __name__=='__main__':
    os.umask(0o077);parser=argparse.ArgumentParser();parser.add_argument('action',choices=['prepare','screen','reuse-reviews','freeze','run','evaluate']);args=parser.parse_args();bind()
    if args.action=='prepare':prepare()
    elif args.action=='screen':asyncio.run(screen())
    elif args.action=='reuse-reviews':reuse_reviews()
    elif args.action=='freeze':freeze_formal()
    elif args.action=='run':asyncio.run(exp.run_formal(800,'broad'))
    else:evaluate()
