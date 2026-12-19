"""External, ephemeral query using the matcher's existing facts and vector index."""
import asyncio
from collections import Counter, OrderedDict
from time import monotonic
from .config import VALIDATION_VERSION
import hashlib
import json
from datetime import datetime
from zoneinfo import ZoneInfo
from .engine import Engine
from .extract import Extractor
from .models import ArchiveRow, digest
from .retrieval import HybridRetriever, tokenize
from .ranking import rerank_candidates
from .conditions import audit_conditions, condition_concepts, requested_concepts
from .trajectory import align, build_frames, focus_concepts, problem_comparison, Frame, frame_comparison

API_VERSION = 'experience-recall-v1'
ZONE = ZoneInfo('Asia/Shanghai')


def task_focus(facts, terms, conditions=()):
    """Prioritize observed problems; task words never become patient facts.

    Planned conditions name states in the question's vocabulary, so they are mapped onto
    the query's own observed concepts here.  A condition with no supporting fact adds
    nothing to focus: it stays UNKNOWN and is recorded in the condition audit.
    """
    requested={}
    for condition in conditions:
        weight=2 if getattr(condition,'priority','support')=='primary' else 1
        for concept in condition_concepts(condition.topic,facts):
            requested[concept]=max(requested.get(concept,0),weight)
    available=list(dict.fromkeys(
        f.concept for f in facts if f.role=='current' and f.polarity!='absent'
        and (f.kind in {'diagnosis','symptom','organ_state'} or f.concept in requested)))
    tokens=set(tokenize(' '.join(terms)))
    scores={concept:0 for concept in available}
    for fact in facts:
        if fact.concept not in scores or fact.role!='current':continue
        # Use bound problem names/system, not generic copied note text.
        overlap=len(tokens & set(tokenize(' '.join((fact.concept,fact.raw_concept,fact.system)))))
        scores[fact.concept]=max(scores[fact.concept],overlap,requested.get(fact.concept,0))
    relevant=sorted((c for c in available if scores[c]>0),key=lambda c:(-scores[c],c))
    if not conditions:
        return relevant[:6] if relevant else focus_concepts(facts)
    return relevant[:12] if relevant else focus_concepts(facts)


def endpoint_comparison(query_facts, candidate_facts, focus, anchor_date, extra_concepts=None):
    """Audit the last observed focused state, never a post-anchor event."""
    def latest(facts,cutoff=None):
        selected={}
        for fact in facts:
            day=fact.event_time.date() if fact.event_time else fact.archive_date
            if fact.role!='current' or fact.concept not in focus or (cutoff and day>cutoff):continue
            if fact.concept not in selected or day>selected[fact.concept][0]:
                selected[fact.concept]=(day,[fact])
            elif day==selected[fact.concept][0]:selected[fact.concept][1].append(fact)
        return [fact for _,items in selected.values() for fact in items]
    queries=latest(query_facts);candidates=latest(candidate_facts,anchor_date)
    stamp=datetime.combine(anchor_date,datetime.min.time())
    comparison=frame_comparison(Frame(stamp,stamp,queries),Frame(stamp,stamp,candidates),focus)
    problems=problem_comparison(queries,candidates,{'path':[comparison]},focus,extra_concepts)
    return {**comparison,'problem_comparison':problems,'score':round(1-comparison['cost'],4),
        'scope':'只比较 Anchor 前各问题最近一次明确观察，不假定未记录期间状态持续；临床可比性另行核验。'}


class TransientExtracts:
    """Per-app memory only. Never add query records to the patient index."""
    def __init__(self, limit=64, ttl=600):
        self.entries = OrderedDict()
        self.limit, self.ttl = limit, ttl
        self.hits = 0

    def key(self, row, config):
        # content_hash covers the full dated document including its provenance.
        return (row.patient_id, row.record_key, row.content_hash, config, VALIDATION_VERSION)

    def get_extract(self, row, config):
        now = monotonic()
        for key, (expires, _) in list(self.entries.items()):
            if expires <= now:
                del self.entries[key]
        key = self.key(row, config)
        if row.content_hash and key in self.entries:
            self.hits += 1
            self.entries.move_to_end(key)
            return self.entries[key][1].model_copy(deep=True)
        return None

    def save_extract(self, row, extraction):
        if (extraction is None or not row.content_hash or extraction.status != 'ready' or not extraction.facts
                or extraction.record_key != row.record_key
                or extraction.validation_version != VALIDATION_VERSION):
            return
        key = self.key(row, extraction.configuration)
        self.entries[key] = (monotonic() + self.ttl, extraction.model_copy(deep=True))
        self.entries.move_to_end(key)
        while len(self.entries) > self.limit:
            self.entries.popitem(last=False)


def source_snapshot(store, candidate):
    # Match facts against the exact parent snapshot, not today's unrelated version.
    parents={(r['source_record_key'],r['source_content_hash']) for r in candidate['records']
             if r.get('source_record_key') and r.get('source_content_hash')}
    if candidate['input_kind']!='summary_day' or len(parents)!=1:
        raise ValueError('经验召回目前要求单一版本的日期化 ICU 摘要')
    with store.connection() as connection:
        record=connection.execute('SELECT payload FROM record_versions WHERE record_key=? AND content_hash=?',
                                  next(iter(parents))).fetchone()
    if not record:
        raise ValueError('匹配事实的父摘要版本不存在')
    row=ArchiveRow.model_validate_json(record[0])
    parent_key,parent_version=next(iter(parents))
    if (row.input_kind!='summary' or row.record_key!=parent_key or row.content_hash!=parent_version
            or row.patient_id!=candidate['patient_id']):
        raise ValueError('匹配事实父摘要的身份或版本不一致')
    return {'proof_version':'summary-snapshot-2','record_id':row.id,'patient_id':row.patient_id,
        'summary_through_date':str(row.archive_date),
        **{field+'_sha256':hashlib.sha256(row.fields.get(field,'').encode()).hexdigest()
            for field in ('post_transfer_condition','transfer_exam_results','transfer_before_or_reason')},
        'snapshot_times':{key:str(row.metadata[key]) if row.metadata.get(key) is not None else None
            for key in ('generated_at','created_at','updated_at')},
        'indexed_source_reference':{'record_key':parent_key,'content_hash':parent_version}}


async def recall(settings, store, providers, request, progress=None, *, query_cache=None):
    # The API serializes jobs, so queued duplicates see the previous completed entry.
    cache = query_cache if query_cache is not None else TransientExtracts()
    hits_before = cache.hits
    started = monotonic()
    extractor=Extractor(settings,providers,cache)
    rows=[]
    for document in request.documents:
        row=ArchiveRow(id=document.document_id,patient_id=request.query_patient_id,
            archive_date=document.document_time.astimezone(ZONE).date(),source='external_query',
            fields={'progress_record':document.text},metadata={
                'analysis_scope':request.analysis_scope,
                'query_document_provenance':document.model_dump(mode='json',exclude={'text'})})
        row.content_hash=digest(row.model_dump(exclude={'content_hash'}))
        rows.append(row)
    extracted=[]
    for start in range(0,len(rows),settings.concurrency):
        extracted.extend(await asyncio.gather(*(extractor.extract(r) for r in rows[start:start+settings.concurrency])))
    if any(ex.status=='failed' for ex in extracted):
        raise ValueError('临时查询的事实抽取失败；不能解释为没有相似病例')
    query_metrics = dict(documents=len(rows), hits=cache.hits-hits_before,
                         elapsed_ms=round((monotonic()-started)*1000, 2))
    facts=[f for ex in extracted for f in ex.facts]
    conditions=list(request.comparison_requirements)
    extra_concepts=requested_concepts(conditions,facts)
    condition_rows=audit_conditions(conditions,facts)
    focus=task_focus(facts,request.focus_terms,conditions)
    # A concept carries the highest priority of the conditions that named it.
    priorities={}
    for condition in conditions:
        for concept in condition_concepts(condition.topic,facts):
            if getattr(condition,'priority','support')=='primary' or concept not in priorities:
                priorities[concept]=getattr(condition,'priority','support')
    if not focus:
        raise ValueError('临时查询没有抽取到可比较的临床问题')
    if progress:progress(.1,'查询事实已抽取，复用已有病例索引')
    cases=await asyncio.to_thread(Engine(settings.recall_index(),store,providers).load_recall_cases)
    excluded=set(request.excluded_patient_ids)|{request.query_patient_id}
    eligible={cid:c for cid,c in cases.items() if c['patient_id'] not in excluded and c['input_kind']=='summary_day'}
    others={cid:c for cid,c in eligible.items() if c['facts']}
    if not others:
        raise ValueError('循迹的候选病例尚无可用事实；请在循迹中完成构建')
    retriever=HybridRetriever(providers,settings.recall_index(),settings.recall_per_channel)
    recalled=await retriever.retrieve(facts,others,focus,extra_concepts=extra_concepts)
    qframes=build_frames(facts,focus)
    aligned=[];windows={};decisions=[];alignment_audit=[]
    # Align first so reranking never sees a candidate's later, unmatched outcome.
    for item in recalled:
        candidate=others[item['case_id']]
        alignment=await asyncio.to_thread(align,qframes,build_frames(candidate['facts'],focus),focus)
        problems=problem_comparison(facts,candidate['facts'],alignment,focus,extra_concepts)
        alignment['problem_comparison']=problems
        alignment_audit.append({'case_id':item['case_id'],'alignment':alignment,
            'candidate_facts_sha256':digest([f.model_dump(mode='json') for f in candidate['facts']])})
        window=alignment.get('candidate_window')
        if not window or (alignment.get('coverage',0)<=0 and problems['matched']==0):
            decision={'case_id':item['case_id'],'stage':'alignment',
                'reason':'no_window' if not window else 'no_problem_or_trajectory_coverage',
                'coverage':alignment.get('coverage',0),'matched_problems':problems['matched']}
            if window:
                reasons=Counter(reason for step in alignment.get('path',[]) for pair in step['pairs']
                                if pair['status']!='matched' for reason in pair.get('reasons',[]))
                decision['comparison_reasons']=dict(reasons)
            decisions.append(decision)
            continue
        if not alignment.get('path'):
            decisions.append({'case_id':item['case_id'],'stage':'alignment','reason':'empty_alignment_path'})
            continue
        # A stable stage may merge many later observations. Experience starts at
        # the observed state matched by the path, not the end of that plateau.
        alignment['full_stage_window']=list(window)
        window=[window[0],alignment['path'][-1]['candidate_date']]
        alignment['candidate_window']=window
        start,end=(datetime.fromisoformat(day).date() for day in window)
        window_facts=[f for f in candidate['facts'] if start<=(f.event_time.date() if f.event_time else f.archive_date)<=end]
        alignment['endpoint_comparison']=endpoint_comparison(facts,candidate['facts'],focus,end,extra_concepts)
        windows[item['case_id']]={**candidate,'facts':window_facts}
        aligned.append({**item,'alignment':alignment})
    if progress:progress(.4,'匹配病程窗口已确定，重排窗口内证据')
    ranked=[];audit=None
    if aligned:
        ranked,audit=await rerank_candidates(providers,settings,facts,windows,focus,aligned,request.top_k,
                                             priorities=priorities if conditions else None,
                                             extra_concepts=extra_concepts)
        # The question's primary conditions lead the formal order and the top_k cut.
        # Without a primary concept every case carries None here, so the older keys
        # alone order the result exactly as before.
        def primary_first(item):
            score=item.get('rerank_primary_score')
            return (0,-score) if score is not None else (1,0.0)
        ranked.sort(key=lambda x:(primary_first(x),
                                  -x['alignment']['endpoint_comparison']['problem_comparison']['coverage'],
                                  -x['alignment']['endpoint_comparison']['score'],
                                  -x['alignment']['problem_comparison']['coverage'],
                                  -x['alignment']['coverage'],-x['alignment']['score'],-x['rerank_score'],x['case_id']))
        if audit is not None:
            audit['final_order']=[{'position':position,'case_id':item['case_id'],
                                   'primary_score':item.get('rerank_primary_score'),
                                   'support_score':item.get('rerank_support_score')}
                                  for position,item in enumerate(ranked,1)]
            audit['final_order_rule']=('主要项重排分优先；同分时按端点覆盖、端点分、对齐覆盖、对齐分、重排分、病例编号排序；'
                                      'top_k 从该顺序截取')
    ranked_ids={item['case_id'] for item in ranked}
    for item in aligned:
        if item['case_id'] not in ranked_ids:
            decisions.append({'case_id':item['case_id'],'stage':'rerank','reason':'outside_rerank_budget'})
    output=[];seen=set();rejections=[]
    for item in ranked:
        candidate=others[item['case_id']]
        if len(output)>=request.top_k:
            decisions.append({'case_id':item['case_id'],'stage':'selection','reason':'outside_top_k'})
            continue
        if candidate['patient_id'] in seen:
            decisions.append({'case_id':item['case_id'],'stage':'selection','reason':'duplicate_patient'})
            continue
        try:proof=await asyncio.to_thread(source_snapshot,store,candidate)
        except ValueError as exc:
            rejections.append({'case_id':item['case_id'],'reason':str(exc)})
            decisions.append({'case_id':item['case_id'],'stage':'source','reason':'source_snapshot_unavailable'})
            continue
        seen.add(candidate['patient_id'])
        output.append({**item,'patient_id':candidate['patient_id'],
            'anchor_date':str(datetime.fromisoformat(item['alignment']['candidate_window'][1]).date()),
            'source_snapshot':proof,'warnings':candidate['warnings']})
        decisions.append({'case_id':item['case_id'],'stage':'selection','reason':'returned'})
    if progress:progress(1,'经验候选召回完成')
    # Per planned condition: where it survived and where it was first lost.  A condition
    # that no returned case supports stays UNKNOWN; it is never read as absent.
    for row in condition_rows:
        statuses=[]
        for item in output:
            comparisons=item['alignment']['endpoint_comparison']['problem_comparison']['items']
            related=[item_ for item_ in comparisons if item_['concept'] in row['query_concepts']]
            status=('missing' if not related else
                    'matched' if any(item_['status']=='matched' for item_ in related) else
                    'conflict' if any(item_['status']=='conflict' for item_ in related) else 'unknown')
            evidence=next((item_['evidence'] for item_ in related if item_['evidence']),None)
            statuses.append({'case_id':item['case_id'],'status':status,
                             'concept':related[0]['concept'] if related else None,
                             'query_fact':evidence['query_fact'] if evidence else None,
                             'candidate_fact':evidence['candidate_fact'] if evidence else None,
                             'candidate_date':item['alignment']['candidate_window'][1]})
        row['returned_case_status']=statuses
        if row['status']=='FOUND_IN_QUERY':
            row['first_loss_stage']=(None if any(state['status'] in ('matched','unknown') for state in statuses)
                                     else 'candidate_comparison')
    return {'api_version':API_VERSION,'candidates':output,'recalled':len(recalled),
            'query_analysis_scope':request.analysis_scope,
            'query_document_provenance':[document.model_dump(mode='json',exclude={'text'}) for document in request.documents],
            'recall_funnel':{'query_documents':len(rows),'query_facts':len(facts),
                'query_focus_concepts':len(focus),'eligible_cases':len(others),'recalled':len(recalled),
                'aligned':len(aligned),'ranked':len(ranked),'source_rejected':len(rejections),
                'returned':len(output)},
            'candidate_decisions':decisions,
            'retrieval_audit':{**(retriever.last_audit or {}), 'query_extraction':query_metrics},'alignment_audit':alignment_audit,
            'eligible_cases':len(others),'unindexed_cases':len(eligible)-len(others),
            'query_facts':[f.model_dump(mode='json') for f in facts],
            'query_warnings':[warning for ex in extracted for warning in ex.warnings],
            'focus':focus,'requested_focus_terms':request.focus_terms,'rerank_audit':audit,'source_rejections':rejections,
            'comparison_conditions':[condition.model_dump(mode='json') for condition in conditions],
            'condition_concepts':sorted(extra_concepts),'condition_audit':condition_rows,
            'original_question_received':bool(request.original_question.strip()),
            'comparison_purpose_received':request.comparison_purpose,
            'source':settings.source_db_name+'.'+settings.source_table,
            'configuration':settings.public(),
            'scope':'候选按已有回顾性摘要对齐；窗口之后的事件未用于重排和可比性判断。'}
