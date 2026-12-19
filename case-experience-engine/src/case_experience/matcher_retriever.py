"""Bridge known context to Circling's shared recall and date-level alignment."""
import asyncio
import re
from datetime import datetime, time
from zoneinfo import ZoneInfo
from .temporal import BoundaryError, make_past

ZONE=ZoneInfo('Asia/Shanghai')
HEADER=re.compile(r'(?m)^\[([^\]\s]+) (\d{4}-\d{2}-\d{2}T[^\s\]]+)[^\]]*\]\n')


def query_documents(request):
    context=request.current_patient_key_context
    documents=[];seen=set()
    def add(identifier,stamp,text,source_key=None,fallback_key=None,dated=False):
        if not text.strip() or (stamp.isoformat(),text) in seen:return
        metadata=(context.source_metadata.get(identifier) or context.source_metadata.get(source_key or identifier)
                  or context.source_metadata.get(fallback_key or identifier))
        if request.analysis_scope!='retrospective_summary' and metadata is None:
            raise BoundaryError('当前资料缺少来源编号、版本及可获知时间，不能用于历史时点分析')
        if request.analysis_scope=='strict_historical' and metadata.time_basis!='verified_availability':
            raise BoundaryError('严格历史预测需要可核验的首次可获知时间，文书日期不能替代')
        snapshot=metadata is not None and metadata.time_basis=='summary_snapshot'
        if snapshot and request.analysis_scope!='retrospective_summary':
            raise BoundaryError('摘要快照时间不能作为历史首次可获知时间，仅可用于回顾性分析')
        available=metadata.available_time if metadata and not snapshot else None
        if available is not None and available>request.query_anchor_time:
            raise BoundaryError('查询上下文含截止时点之后才可获知的文书')
        if stamp>request.query_anchor_time:
            raise BoundaryError('查询上下文含截止时点之后的文书')
        seen.add((stamp.isoformat(),text))
        documents.append({'document_id':identifier,'document_time':stamp.isoformat(),
                          'available_at':available.isoformat() if available is not None else None,
                          'availability_basis':metadata.time_basis if metadata else 'unknown',
                          'snapshot_at':metadata.available_time.isoformat() if snapshot else None,
                          'source_id':metadata.source_id if metadata else None,
                          'source_segments':[source_key] if source_key else [],
                          'source_version':metadata.version if metadata else None,
                          'document_time_basis':('event_date' if snapshot else 'document_timestamp') if dated else 'context_anchor',
                          'text':text})
    for field in ('patient_summary','recent_course'):
        value=getattr(context,field);heads=list(HEADER.finditer(value))
        if not heads:
            add(field,request.query_anchor_time,value);continue
        preamble=value[:heads[0].start()]
        preamble=re.sub(r'^【近期范围：最近[1-3]个有记录日期（非连续72小时）：\d{4}-\d{2}-\d{2}(?:, \d{4}-\d{2}-\d{2}){0,2}】\n','',preamble)
        # This generated scope notice is not a clinical source document.
        if not (request.analysis_scope=='retrospective_summary' and preamble.strip()==
                '【回顾性摘要；可能受后续信息影响；事件日期按天，非当时已知病情】'):
            add(field+'_preamble',request.query_anchor_time,preamble,fallback_key=field)
        for i,head in enumerate(heads):
            stamp=datetime.fromisoformat(head[2])
            add(field+'_'+str(i),stamp,value[head.end():heads[i+1].start() if i+1<len(heads) else len(value)].strip(),
                source_key=head[1],fallback_key=field,dated=True)
    structured='\n'.join(context.current_key_issues+context.current_treatments+context.organ_support)
    add('current_structured_state',request.query_anchor_time,structured)
    if not documents:raise BoundaryError('当前患者缺少可检索的已知状态')
    # One cumulative snapshot can contain many exact clauses for the same day.
    # Keep every segment ID while sharing its parent version/date, rather than
    # turning each clause into an independent model call or dropping excess ones.
    grouped=[];snapshot_groups={}
    for document in documents:
        if document['availability_basis']!='summary_snapshot':
            grouped.append(document);continue
        key=tuple(document[field] for field in ('source_id','source_version','document_time','snapshot_at','document_time_basis'))
        previous=snapshot_groups.get(key)
        if previous is not None and len(previous['text'])+len(document['text'])+1<=12000:
            previous['text']+='\n'+document['text']
            previous['source_segments'].extend(document['source_segments'])
        else:
            grouped.append(document);snapshot_groups[key]=document
    return grouped


class MatcherRetriever:
    def __init__(self,settings,matcher,source):
        self.s=settings;self.matcher=matcher;self.source=source

    async def search(self,request,plan,trace):
        if request.analysis_scope=='strict_historical':
            raise BoundaryError('当前共享召回基于回顾性摘要，不能用于严格历史预测；需原始时点索引')
        if self.s.source_kind!='icu_summary' or not hasattr(self.source,'get_with_snapshot'):
            raise BoundaryError('共享循迹召回当前需要配置 ICU 摘要证据源')
        # The question and plan conditions travel with the known state so the matcher can
        # map each condition onto the query's own pre-anchor facts.  They direct lookup
        # only; the matcher must not turn them into patient facts.
        conditions=[] if plan is None else [
            {'topic':rule.topic,'goals':[goal.value for goal in rule.goals],
             'required_topics':list(rule.required_topics),'priority':rule.priority}
            for rule in plan.comparison_requirements]
        purpose=('' if plan is None else
                 (plan.task_description+' '+plan.case_utility_query)[:1000])
        payload={'query_patient_id':request.query_patient_id,'anchor_time':request.query_anchor_time.isoformat(),
                 'analysis_scope':request.analysis_scope,
                 'documents':query_documents(request),'excluded_patient_ids':request.excluded_patient_ids,
                 'focus_terms':plan.focus if plan else [],'top_k':20,
                 'original_question':request.doctor_question,
                 'comparison_purpose':purpose,'comparison_requirements':conditions}
        broad=request.experience_recall_mode=='broad'
        trace.save('matcher_recall_request',payload)
        result=await self.matcher.recall_broad(payload) if broad else await self.matcher.recall(payload)
        trace.save('matcher_recall',result)
        # Every planned condition is recorded with the stage it survived to, so a
        # condition that never became a comparable state is visible instead of missing.
        if result.get('condition_audit') is not None:
            trace.save('matcher_condition_audit',result['condition_audit'])
            trace.diagnostics['matcher_condition_audit']=[
                {'topic':row.get('topic'),'priority':row.get('priority'),'status':row.get('status'),
                 'query_concepts':row.get('query_concepts'),'fact_kinds':row.get('fact_kinds'),
                 'first_loss_stage':row.get('first_loss_stage')}
                for row in result['condition_audit']]
        if result.get('focus') is not None:
            trace.diagnostics['matcher_focus']=result['focus']
        if result.get('retrieval_audit') is not None:
            trace.save('05_retrieval_audit',result['retrieval_audit'])
        if 'alignment_audit' in result:
            trace.save('06_alignment_audit',result['alignment_audit'])
        if result.get('api_version')!='experience-recall-v1':raise BoundaryError('循迹经验召回接口版本不兼容')
        if broad and result.get('recall_mode')!='broad':raise BoundaryError('循迹宽松召回方式不匹配')
        if result.get('source')!=self.s.source_db_name+'.'+self.s.source_table:
            raise BoundaryError('循迹与经验服务配置的病例来源不一致')
        trace.diagnostics.update(retrieval_backend='matcher',score_kind='lexical_state_overlap' if broad else 'matcher_window_rerank',
            min_score=None if broad else self.s.rerank_min_score,matcher_job_id=result['job_id'],
            matcher_recalled_count=result['recalled'],matcher_eligible_cases=result['eligible_cases'],
            matcher_unindexed_cases=result['unindexed_cases'])
        cases=[];rejections=[];excluded=set(request.excluded_patient_ids)|{request.query_patient_id}
        seen=set()
        async def resolve(item):
            pid=item['patient_id']
            if pid in excluded:raise BoundaryError('循迹返回被排除的患者')
            timeline,proof=await self.source.get_with_snapshot(pid)
            indexed_proof=item['source_snapshot']
            if proof!={key:indexed_proof.get(key) for key in proof}:
                raise BoundaryError('匹配摘要源版本已变化，请在循迹刷新该病例')
            if proof.get('proof_version')=='summary-snapshot-2':
                reference=indexed_proof.get('indexed_source_reference',{})
                if (not isinstance(reference,dict) or
                        not re.fullmatch(r'[0-9a-f]{24}',str(reference.get('record_key',''))) or
                        not re.fullmatch(r'[0-9a-f]{64}',str(reference.get('content_hash','')))):
                    raise BoundaryError('匹配摘要缺少可回查的索引父版本')
            anchor=datetime.combine(datetime.fromisoformat(item['anchor_date']).date(),time.min,ZONE)
            case=make_past(timeline,anchor,allow_retrospective=True)
            case.similarity_score=item['similarity_score'] if broad else item['alignment']['score'];case.rerank_score=item['rerank_score']
            return case
        rows=result['candidates']
        reads=await asyncio.gather(*(resolve(row) for row in rows),return_exceptions=True)
        # The matcher's own order is kept as matcher_rank.  A row dropped here for its
        # source, identity or patient duplicate keeps that rank and the reason, and the
        # display index is assigned separately, so a gap in the displayed ranks is
        # explainable instead of silently closing over the removed candidate.
        bridge=[]
        for matcher_rank,(row,value) in enumerate(zip(rows,reads),1):
            entry={'matcher_rank':matcher_rank,'patient_id':row['patient_id'],
                   'matcher_similarity_score':(row.get('similarity_score') if broad else
                                               (row.get('alignment') or {}).get('score')),
                   'matcher_rerank_score':row.get('rerank_score')}
            if isinstance(value,BaseException):
                reason=str(value) if isinstance(value,BoundaryError) else type(value).__name__
                rejections.append({'patient_id':row['patient_id'],'reason':reason,'matcher_rank':matcher_rank})
                bridge.append({**entry,'disposition':'source_rejected','reason':reason,'display_rank':None})
                continue
            if value.patient_id in seen:
                bridge.append({**entry,'disposition':'duplicate_patient','reason':'同一患者已在更高名次返回','display_rank':None})
                continue
            seen.add(value.patient_id)
            value.matcher_rank=matcher_rank;value.original_rank=matcher_rank;value.rank=len(cases)+1
            cases.append(value)
            bridge.append({**entry,'disposition':'kept','reason':'','display_rank':value.rank,'case_id':value.case_id})
        trace.save('matcher_bridge_audit',bridge)
        trace.diagnostics['matcher_returned_count']=len(rows)
        trace.diagnostics['matcher_local_source_rejected_count']=len(rejections)
        trace.diagnostics['matcher_bridge_kept_count']=len(cases)
        trace.diagnostics['matcher_bridge_rank_gaps']=[item['matcher_rank'] for item in bridge
            if item['disposition']!='kept']
        trace.diagnostics['matcher_bridge_dispositions']={
            name:sum(item['disposition']==name for item in bridge)
            for name in ('kept','source_rejected','duplicate_patient')}
        if result.get('recall_funnel'):
            trace.diagnostics['matcher_recall_funnel']=result['recall_funnel']
        trace.save('matcher_source_rejections',rejections)
        return cases
