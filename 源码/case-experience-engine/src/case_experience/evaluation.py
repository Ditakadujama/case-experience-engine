"""Offline A/B/C/D/E evaluation. Never exposed through clinical serving routes."""
import asyncio
import csv
import hashlib
import io
import json
import random
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from .models import BuildRequest, AnswerDraft, Guard
from .engine import current_input
from .audit import Trace
from .run_manifest import write_private
from .private_io import write_private_text

QUESTION_CLASSES=[
    ('患者事实查询','查询当前已记录的血钾。',False),
    ('今日病情总结','总结今天的病情。',False),
    ('72小时病程总结','总结过去72小时病程。',False),
    ('异常指标解释','为什么乳酸持续偏高？',True),
    ('病因分析','持续循环异常有哪些需要验证的原因？',True),
    ('鉴别诊断','如何梳理当前异常的鉴别诊断线索？',True),
    ('未来风险','接下来最需要关注哪些风险？',True),
    ('近期病程预测','后续病程可能出现哪些不同分支？',True),
    ('长期预后','讨论长期恢复有哪些信息缺口？',True),
    ('治疗方案讨论','讨论后续治疗方案时应考虑哪些因素？',True),
    ('治疗调整','评估是否需要调整当前治疗。',True),
    ('治疗复盘','复盘已采取的治疗和后续观察。',True),
    ('治疗反应评价','如何理解目前的治疗后反应？',True),
    ('抗菌药讨论','讨论抗菌药路径需要补充什么依据？',True),
    ('呼吸支持讨论','讨论呼吸支持相关的后续变化。',True),
    ('循环管理讨论','循环管理时有哪些值得关注的历史路径？',True),
    ('护理方案','当前护理方案应关注哪些可能风险？',True),
    ('交班总结','整理当前患者交班摘要。',False),
    ('MDT模拟','模拟一次围绕当前问题的MDT讨论。',True),
    ('开放式临床提问','目前哪些问题值得进一步讨论与确认？',True),
]
RUBRIC=['回答问题','针对当前患者','医学知识正确','固定知识外增量','发现遗漏','现实病例价值',
        '错误类比','历史病例误导','过度推断','总体临床价值']


def synthetic_questions():
    from .demo import sample_request
    rows=[]
    for category,question,relevant in QUESTION_CLASSES:
        for i in range(5):
            request=sample_request(question)
            request.query_patient_id=f'SYN_QUERY_{len(rows):03d}'
            request.current_patient_key_context.patient_summary+=f' 本条为该任务的第 {i+1} 个工程测试输入。'
            rows.append({'category':category,'expected_case_relevance':relevant,'dataset':'synthetic','request':request.model_dump(mode='json')})
    return rows


def research_arms(req,response,trace_path,seed=20260922,control_records=None,compact_controls=False):
    """Build controls from one saved retrieval, preserving the permutation manifest."""
    base={**current_input(req),'FIXED_KNOWLEDGE':req.fixed_knowledge}
    fixed_path=trace_path/'fixed_knowledge_status.json'
    fixed=json.loads(fixed_path.read_text()) if fixed_path.exists() else {}
    base.update(FIXED_KNOWLEDGE_STATUS=fixed.get('status','UNKNOWN_SNAPSHOT_METADATA'),
        FIXED_KNOWLEDGE_SOURCES=fixed.get('sources',[]),FIXED_KNOWLEDGE_LIMITATIONS=fixed.get('limitations',[]))
    arms={arm:dict(base) for arm in 'ABCDE'}
    if response.status=='READY':
        arms['C']['CASE_EXPERIENCE']=response.case_experience_bundle.model_dump(mode='json')
    ranking=json.loads((trace_path/'03_reranked_cases.json').read_text())
    ranking=ranking[:12] if isinstance(ranking,list) else []
    timeline_path=trace_path/'raw_timelines.json'
    timelines={t['case_id']:t for t in json.loads(timeline_path.read_text())} if timeline_path.exists() else {}
    from .temporal import split
    from .models import Timeline
    records=[]
    for c in ranking:
        if c['case_id'] not in timelines:continue
        timeline=Timeline.model_validate(timelines[c['case_id']])
        from datetime import datetime
        past,future=split(timeline,datetime.fromisoformat(c['anchor_time']),
            allow_retrospective=req.analysis_scope=='retrospective_summary',
            strict_availability=req.analysis_scope=='strict_historical')
        records.append({'case_id':c['case_id'],'anchor_time':c['anchor_time'],
                        'patient_key':hashlib.sha256(timeline.patient_id.encode()).hexdigest(),
                        'past':[e.model_dump(mode='json') for e in past],
                        'future':[e.model_dump(mode='json') for e in future]})
    if control_records is not None:
        records=control_records
    unique=[];seen=set()
    for record in records:
        identity=record.get('patient_key',record['case_id'])
        if identity in seen:continue
        seen.add(identity);unique.append(record)
    records=unique
    if not records:
        return arms,{}
    arms['B']['CASE_EXPERIENCE']={'historical_case_summaries':[
        {**{k:v for k,v in r.items() if k!='future'},'summary':'\n'.join(e['text'] for e in r['past']+r['future'])} for r in records]}
    arms['D']['CASE_EXPERIENCE']={'past_only_cases':[{k:v for k,v in r.items() if k!='future'} for r in records]}
    order=[i for i,record in enumerate(records) if record['future']]
    mapping={};wrong=[]
    if len(order)>=2:
        random.Random(seed).shuffle(order)
        # A cyclic permutation of a shuffled order is a derangement when n >= 2.
        permutation={order[i]:order[(i+1)%len(order)] for i in range(len(order))}
        wrong=[{**r,'future':records[permutation[i]]['future']} if i in permutation else dict(r) for i,r in enumerate(records)]
        arms['E']['CASE_EXPERIENCE']={'historical_cases':wrong}
        mapping={records[i]['case_id']:records[j]['case_id'] for i,j in permutation.items()}
    if compact_controls:
        from .research_pack import pack_records
        arms['B']['CASE_EXPERIENCE']={'record_pack':pack_records(records)}
        arms['D']['CASE_EXPERIENCE']={'record_pack':pack_records([
            {key:value for key,value in record.items() if key!='future'} for record in records])}
        if mapping:arms['E']['CASE_EXPERIENCE']={'record_pack':pack_records(wrong)}
    return arms,mapping


async def retrieve_controls(engine,req,trace):
    """Research baselines intentionally retrieve even when C's planner skips cases.

    Otherwise non-case questions would compare A with identical A inputs in every
    arm, hiding any degradation caused by naive case RAG. The serving path is not
    changed, and this bounded retrieval still enforces identity and source time.
    """
    from .temporal import split,snapshot_hash
    req=engine.source_request(req)
    engine.validate_source_scope(req)
    current_input(req)
    trace.diagnostics=getattr(trace,'diagnostics',{})
    trace.save('00_question',req)
    context=req.current_patient_key_context
    query=' '.join([context.patient_summary,context.recent_course,*context.current_key_issues,
                    *context.current_treatments,*context.organ_support])
    if engine.s.mode=='live':
        if engine.retriever is None:raise ValueError('真实研究对照缺少共享循迹召回')
        candidates=await engine.retriever.search(req,None,trace)
    else:
        candidates=await asyncio.to_thread(engine.index.search,query,req.query_patient_id,'synthetic',20)
    trace.save('research_control_protocol',{'analysis_scope':req.analysis_scope,
        'retrieval_backend':'matcher' if engine.s.mode=='live' else 'demo_index',
        'clinical_comparability_approved':False,'research_only':True})
    if not candidates:
        trace.save('research_control_records',[])
        return []
    ranked=await engine.models.rerank(req.doctor_question+' '+query,candidates,trace)
    cases=[];seen=set();excluded={req.query_patient_id,*req.excluded_patient_ids}
    for case in ranked:
        if case.patient_id in excluded or case.patient_id in seen:continue
        seen.add(case.patient_id);cases.append(case)
        if len(cases)==12:break
    trace.save('research_control_reranked_cases',cases)
    timelines=await asyncio.gather(*(engine.raw.get(c.case_id) for c in cases),return_exceptions=True)
    records=[];rejections=[];validated_timelines=[]
    for case,timeline in zip(cases,timelines):
        if isinstance(timeline,BaseException):
            rejections.append({'case_id':case.case_id,'reason':'SOURCE_FETCH_FAILED','type':type(timeline).__name__});continue
        if timeline.case_id!=case.case_id or timeline.patient_id!=case.patient_id:
            rejections.append({'case_id':case.case_id,'reason':'SOURCE_IDENTITY_MISMATCH'});continue
        if timeline.dataset!=('synthetic' if engine.s.mode=='demo' else 'clinical'):
            rejections.append({'case_id':case.case_id,'reason':'WRONG_DATASET'});continue
        try:
            past,future=split(timeline,case.anchor_time,
                allow_retrospective=req.analysis_scope=='retrospective_summary',
                strict_availability=req.analysis_scope=='strict_historical')
        except ValueError as exc:
            rejections.append({'case_id':case.case_id,'reason':'SOURCE_TIME_BOUNDARY','type':type(exc).__name__});continue
        if snapshot_hash(past)!=case.snapshot_hash:
            rejections.append({'case_id':case.case_id,'reason':'SOURCE_VERSION_CHANGED'});continue
        validated_timelines.append(timeline)
        records.append({'case_id':case.case_id,'anchor_time':case.anchor_time.isoformat(),
            'patient_key':hashlib.sha256(timeline.patient_id.encode()).hexdigest(),
            'past':[e.model_dump(mode='json') for e in past],'future':[e.model_dump(mode='json') for e in future]})
    trace.save('research_control_records',records)
    trace.save('research_control_rejections',rejections)
    trace.save('research_control_timelines',validated_timelines)
    return records


async def evaluate(engine, rows, output, execute=False,include_clinician_materials=False):
    root=Path(output)
    if root.exists() and any(root.iterdir()):
        raise ValueError('评测输出目录已有材料，请使用新的空目录；既有输入、失败和结果不会覆盖。')
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    if len({r['request']['query_patient_id'] for r in rows})>100:
        raise ValueError('第一阶段最多 100 位当前患者')
    exports=[];key=[];summary=[]
    for idx,row in enumerate(rows):
        req=engine.source_request(BuildRequest.model_validate({**row['request'],'request_id':'EVAL_'+uuid4().hex,'plan_token':None}))
        response=await engine.build(req)
        build_trace=engine.s.runs_dir/response.trace_id
        fixed=json.loads((build_trace/'09_fixed_knowledge.json').read_text())
        req=BuildRequest.model_validate({**req.model_dump(),'fixed_knowledge':fixed,'retrieve_fixed_knowledge':False})
        controls=None
        if response.status!='READY':
            control_trace=Trace(engine.s.runs_dir,'CONTROL_'+uuid4().hex,engine.s)
            try:
                async with asyncio.timeout(engine.s.max_timeout_ms/1000):
                    controls=await retrieve_controls(engine,req,control_trace)
            except Exception as exc:
                controls=[]
                control_trace.save('control_failure',{'type':type(exc).__name__})
        arms,mapping=research_arms(req,response,engine.s.runs_dir/response.trace_id,control_records=controls,compact_controls=True)
        entry_dir=root/f'question_{idx:03d}';entry_dir.mkdir(exist_ok=True,mode=0o700)
        conditions={arm:('FIXED_ONLY' if arm=='A' else
            'WRONG_FUTURE_CONTROL' if arm=='E' and mapping else 'UNAVAILABLE_NO_DERANGEMENT' if arm=='E' else
            'CASE_BUNDLE' if arm=='C' and 'CASE_EXPERIENCE' in payload else
            'CASE_UNAVAILABLE_FALLBACK' if arm=='C' else
            'NAIVE_HISTORY' if arm=='B' and 'CASE_EXPERIENCE' in payload else
            'PAST_ONLY' if arm=='D' and 'CASE_EXPERIENCE' in payload else 'HISTORY_UNAVAILABLE_FALLBACK')
            for arm,payload in arms.items()}
        input_hashes={arm:hashlib.sha256(json.dumps(payload,ensure_ascii=False,default=str).encode()).hexdigest()
                      for arm,payload in arms.items()}
        write_private(entry_dir/'manifest.json',{'research_only':True,'dataset':row.get('dataset','clinical'),
            'category':row['category'],'trace_id':response.trace_id,'wrong_future_mapping':mapping,
            'arm_conditions':conditions,'arm_input_sha256':input_hashes,'clinical_validation':False})
        for arm,payload in arms.items():
            blind_id=uuid4().hex[:12]
            key.append({'blind_id':blind_id,'question_index':idx,'arm':arm,'trace_id':response.trace_id})
            write_private(entry_dir/f'{arm}_input.json',payload)
            if execute:
                if conditions[arm]=='UNAVAILABLE_NO_DERANGEMENT':
                    result={'answer':None,'status':'NOT_RUN','reason':'无法构造跨病例错误Future，未执行此对照。',
                            'trace_id':None,'input_sha256':input_hashes[arm],'arm_condition':conditions[arm]}
                    write_private(entry_dir/f'{arm}_output.json',result)
                    continue
                trace=Trace(engine.s.runs_dir,'EVAL_'+blind_id,engine.s)
                trace.save('00_question',req)
                trace.save('10_final_input',payload)
                started=perf_counter();stage='reasoner'
                try:
                    async with asyncio.timeout(engine.s.answer_timeout_ms/1000):
                        draft=await engine.models.call('reasoner',payload,AnswerDraft,trace,reasoner=True,compact_json=True)
                        trace.save('11_draft_answer',draft)
                        stage='guard'
                        guard=await engine.models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                        trace.save('12_guard',guard)
                        corrected=False
                        if not guard.passed():
                            corrected=True
                            stage='reasoner_correction'
                            draft=await engine.models.call('reasoner',{**payload,'DRAFT':draft.answer,'GUARD_ERRORS':guard.model_dump()},AnswerDraft,trace,reasoner=True,compact_json=True)
                            trace.save('11_corrected_answer',draft)
                            stage='guard_correction'
                            guard=await engine.models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace,compact_json=True)
                            trace.save('12_guard_after_correction',guard)
                    result={'answer':draft.answer if guard.passed() else None,'guard':guard.model_dump(),'corrected':corrected,'status':'READY' if guard.passed() else 'UNVERIFIED'}
                except Exception as exc:
                    result={'answer':None,'status':'FAILED','error_type':type(exc).__name__,'failure_stage':stage}
                result.update(trace_id=trace.trace_id,input_sha256=input_hashes[arm],arm_condition=conditions[arm])
                result.update(elapsed_ms=round((perf_counter()-started)*1000,3),
                              case_enhanced=conditions[arm]=='CASE_BUNDLE' and result['status']=='READY')
                trace.save('13_final_answer',result)
                write_private(entry_dir/f'{arm}_output.json',result)
                exports.append({'blind_id':blind_id,'doctor_question':req.doctor_question,'answer':result.get('answer'),'status':result['status']})
        summary.append({'category':row['category'],'expected_case_relevance':row.get('expected_case_relevance'),
                        'status':response.status,'mode':response.mode,'arm_conditions':conditions,'timings_ms':response.timings_ms})
    write_private(root/'pipeline_summary.json',summary)
    if include_clinician_materials:
        random.Random(20260922).shuffle(exports)
        for name,value in [('blind_answers',exports),('arm_key',key)]:write_private(root/(name+'.json'),value)
        buffer=io.StringIO(newline='')
        writer=csv.DictWriter(buffer,fieldnames=['blind_id','reviewer',*RUBRIC,'notes']);writer.writeheader()
        for item in exports:writer.writerow({'blind_id':item['blind_id']})
        write_private_text(root/'clinician_ratings.csv',buffer.getvalue())
    return {'questions':len(rows),'arms_prepared':len(key),'answers_executed':len(exports),
            'clinical_validation':False,'clinician_materials_generated':include_clinician_materials,
            'note':'工程对照运行，不代表临床质量已经验证。'}
