"""Audit missing site fields against the exact extraction source occurrence.

Automatic mention review only. No fact, comparison rule or clinical output is
changed. A bound literal span is not independent medical semantic validation.
"""
import asyncio
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0,MATCHER_STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
sys.path.insert(0,STAGE+'/src')
import httpx
from pydantic import BaseModel,ConfigDict,Field
from typing import Literal
from clinical_matcher.config import Settings as MatcherSettings
from clinical_matcher.store import Store
from clinical_matcher.engine import Engine
from clinical_matcher.models import ArchiveRow,ExperienceRecallRequest,Fact,digest
from case_experience.audit import Trace
from case_experience.config import Settings
from case_experience.matcher_retriever import query_documents
from case_experience.models import BuildRequest
import case_experience.provider as provider

root=Path(__file__).resolve().parent
os.umask(0o077);os.chdir('/data/case-experience-engine')
parent=root.parent/'normal-recall-artifacts-recovery-v1'
summary=json.loads((parent/'summary.json').read_text())
original=parent/'traces'/summary['trace_id']
response=json.loads((original/'matcher_recall.json').read_text())
request=BuildRequest.model_validate_json((original/'00_question.json').read_text())
documents=ExperienceRecallRequest.model_validate({'query_patient_id':request.query_patient_id,
    'anchor_time':request.query_anchor_time,'analysis_scope':request.analysis_scope,
    'documents':query_documents(request)}).documents
query_rows={}
for document in documents:
    row=ArchiveRow(id=document.document_id,patient_id=request.query_patient_id,
        archive_date=document.document_time.astimezone(ZoneInfo('Asia/Shanghai')).date(),source='external_query',
        fields={'progress_record':document.text},metadata={'analysis_scope':request.analysis_scope,
            'query_document_provenance':document.model_dump(mode='json',exclude={'text'})})
    row.content_hash=digest(row.model_dump(exclude={'content_hash'}));query_rows[row.record_key]=row
matcher_settings=MatcherSettings.load(Path('/data/clinical-trajectory-matcher'))
store=Store(matcher_settings);cases=Engine(matcher_settings,store).load_recall_cases()
query={item['id']:Fact.model_validate(item) for item in response['query_facts']}
targets={};versions=0
for item in response['alignment_audit']:
    facts=cases[item['case_id']]['facts']
    assert digest([fact.model_dump(mode='json') for fact in facts])==item['candidate_facts_sha256']
    versions+=1;by_id={fact.id:fact for fact in facts}
    for step in item['alignment'].get('path',[]):
        for pair in step.get('pairs',[]):
            if '症状缺少明确部位' not in pair.get('reasons',[]):continue
            for origin,fact in [('query',query[pair['query_fact']]),('candidate',by_id[pair['candidate_fact']])]:
                targets[(origin,fact.id)]=fact

prepared=[]
for number,((origin,_),fact) in enumerate(sorted(targets.items()),1):
    if origin=='query':row=query_rows[fact.record_key]
    else:
        with store.connection() as database:
            saved=database.execute('SELECT payload FROM record_versions WHERE record_key=%s AND content_hash=%s',
                                   (fact.record_key,fact.evidence.content_hash)).fetchone()
        assert saved is not None
        row=ArchiveRow.model_validate_json(saved['payload'])
    text=row.fields[fact.evidence.field]
    assert row.content_hash==fact.evidence.content_hash
    assert text[fact.evidence.start:fact.evidence.end]==fact.evidence.quote
    clauses={}
    for match in re.finditer(r'[^；。\n]+[；。]?',text):
        if match.start()<fact.evidence.end and match.end()>fact.evidence.start:
            clauses['C'+str(len(clauses)+1).zfill(3)]={'text':match.group(),'start':match.start(),'end':match.end()}
    assert clauses
    prepared.append({'sample':f'S{number:03d}','origin':origin,'fact':fact.model_dump(mode='json'),
        'source_field_sha256':hashlib.sha256(text.encode()).hexdigest(),'clauses':clauses})
(root/'prepared.private.json').write_text(json.dumps(prepared,ensure_ascii=False,indent=2))

class Selection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sample:str
    status:Literal['EXPLICIT_SITE_MENTION','NOT_EXPLICIT','AMBIGUOUS']
    clause_ref:str|None=None
    site_quote:str=Field(default='',max_length=80)

class Batch(BaseModel):
    model_config=ConfigDict(extra='forbid')
    cases:list[Selection]

prompt='''检查结构化事实缺少解剖部位是否因为模型漏抽。只看给定原文，不推断隐含解剖部位，不因已知医学知识补写部位。原文只写咳嗽、意识状态等，不表示它明确写了具体部位。
逐条返回sample和status。EXPLICIT_SITE_MENTION只用于给定原文明确写了与该raw_concept直接相关的解剖部位；clause_ref选择该条给定编号，site_quote逐字摘取部位短语。不能选择同一句里另一病症的部位。未明示则NOT_EXPLICIT；关联不清楚则AMBIGUOUS，这两类clause_ref=null、site_quote=""。不决定是否临床可比，不给诊疗建议。'''
(root/'site_review.txt').write_text(prompt)
provider.PROMPT_ROOT=root
provider.PROMPT_VERSION='site-completeness-audit-1.0.0'
settings=Settings.load().model_copy(update={'runs_dir':root/'traces','max_output_tokens':2200})
protocol={'targets':len(prepared),'candidate_fact_versions_verified':versions,'fact_changes':False,
    'source':'immutable extraction input fields, not independently verified original HIS/LIS documents',
    'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    'prompt_sha256':hashlib.sha256(prompt.encode()).hexdigest(),'model':settings.planner_model}
(root/'protocol.json').write_text(json.dumps(protocol,indent=2))

async def main():
    results=[]
    async with httpx.AsyncClient(trust_env=False,timeout=settings.http_timeout_seconds) as http:
        models=provider.Models(settings,http)
        for offset in range(0,len(prepared),4):
            items=prepared[offset:offset+4];trace=Trace(settings.runs_dir,f'SITE_{offset//4:02d}',settings)
            payload={'cases':[{'sample':item['sample'],'raw_concept':item['fact']['raw_concept'],
                'clauses':item['clauses']} for item in items]}
            trace.save('source_proof',items)
            try:
                output=await models.call('site_review',payload,Batch,trace)
                sources={item['sample']:item for item in items}
                assert len(output.cases)==len(sources) and {row.sample for row in output.cases}==set(sources)
                for selection in output.cases:
                    source=sources[selection.sample]
                    if selection.status=='EXPLICIT_SITE_MENTION':
                        assert selection.site_quote and selection.clause_ref in source['clauses']
                        clause=source['clauses'][selection.clause_ref]['text']
                        assert selection.site_quote in clause and source['fact']['raw_concept'] in clause
                    else:assert selection.clause_ref is None and selection.site_quote==''
                trace.save('validated_selection',output)
                result={'status':'VALIDATED','samples':len(items),'selections':dict(Counter(row.status for row in output.cases))}
            except Exception as exc:
                result={'status':'FAILED','samples':len(items),'error_type':type(exc).__name__}
            trace.save('result',result);results.append(result)
            print(json.dumps(result),flush=True)
    counts=Counter()
    for result in results:counts.update(result.get('selections',{}))
    report={'status':'FINISHED','targets':len(prepared),'validated_samples':sum(r['samples'] for r in results if r['status']=='VALIDATED'),
        'model_selection_counts':dict(counts),'failed_batches':sum(r['status']=='FAILED' for r in results),
        'scope':'automatic literal-site mention review; no clinical comparability decision or data changes'}
    (root/'summary.json').write_text(json.dumps(report,indent=2));print(json.dumps(report),flush=True)

asyncio.run(main())
