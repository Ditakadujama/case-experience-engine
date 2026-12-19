"""Bounded reranking of cited evidence; full facts remain available to verification."""
import asyncio
from collections import defaultdict

from .models import digest
from .retrieval import documents, tokenize
from .trajectory import CLINICAL_KINDS, concept_equal


def shortlist(recalled,cases,focus,limit):
    """Reserve routes for fusion, vector leaders, and every explicit problem."""
    recalled_ids={x['case_id'] for x in recalled}
    by_concept={cid:{f.concept for f in item['facts'] if f.role=='current' and f.kind in CLINICAL_KINDS and f.polarity!='absent'}
                for cid,item in cases.items() if cid in recalled_ids}
    explicit=sorted([x for x in recalled if x['channels'].get('concept',{}).get('score',0)>0],
                    key=lambda x:(-x['channels']['concept']['score'],-x['fusion_score'],x['case_id']))
    vector=sorted([x for x in recalled if 'vector' in x['channels']],key=lambda x:(x['channels']['vector']['rank'],x['case_id']))
    lanes=[recalled,explicit,vector]
    lanes.extend([x for x in recalled if any(concept_equal(concept,c) for c in by_concept[x['case_id']])] for concept in focus)
    output=[];seen=set()
    for rank in range(len(recalled)):
        for lane in lanes:
            if rank>=len(lane):continue
            item=lane[rank]
            if item['case_id'] in seen:continue
            seen.add(item['case_id']);output.append(item)
            if len(output)>=limit:return output
    return output


def representative_documents(facts,concept,limit,extra_concepts=None):
    """Keep relevant endpoints, a critical event, and state diversity within a cap.

    These are rerank samples, never a replacement for the stored clinical timeline.
    Every returned text is an existing evidence chunk, not a generated summary.
    ``extra_concepts`` lets a requested lab/treatment condition reach rerank: without it
    ``documents()`` keeps only clinical problem kinds and the query fragment is empty.
    """
    if limit<=0:return []
    by_id={f.id:f for f in facts if f.role=='current'}
    docs=documents(facts,extra_concepts)
    tokens=set(tokenize(concept))
    def rank(doc):
        f=by_id[doc['fact_id']];overlap=len(tokens&set(tokenize(doc['text'])))/max(len(tokens),1)
        return (not concept_equal(f.concept,concept),-overlap,not f.critical,str(f.archive_date),f.id,doc['text'])
    docs.sort(key=rank)
    if not docs:return []
    selected=[];seen=set()
    def add(doc):
        if doc and doc['text'] not in seen and len(selected)<limit:
            selected.append(doc);seen.add(doc['text'])
    add(docs[0])
    related=[d for d in docs if concept_equal(d['concept'],concept)]
    if related:add(max(related,key=lambda d:(str(by_id[d['fact_id']].archive_date),d['fact_id'],d['text'])))
    add(next((d for d in docs if by_id[d['fact_id']].critical and d['text'] not in seen),None))
    def signature(doc):
        f=by_id[doc['fact_id']]
        return f.concept,f.site,f.laterality,f.polarity,f.state
    for doc in docs:
        if signature(doc) not in {signature(d) for d in selected}:add(doc)
    for doc in docs:add(doc)
    return selected


async def rerank_candidates(providers,settings,query_facts,cases,focus,recalled,minimum_candidates=1,progress=None,priorities=None,extra_concepts=None):
    selected=shortlist(recalled,cases,focus,max(settings.rerank_candidates,minimum_candidates))
    tasks=[];evidence={item['case_id']:{} for item in selected}
    for concept in focus:
        queries=representative_documents([f for f in query_facts if f.concept==concept],concept,
                                         settings.rerank_query_documents,extra_concepts)
        docs=[];owners=[]
        for item in selected:
            cid=item['case_id']
            parts=representative_documents(cases[cid]['facts'],concept,settings.rerank_case_documents,
                                           extra_concepts)
            evidence[cid][concept]={'query':[{'fact_id':d['fact_id'],'text_hash':digest(d['text'])} for d in queries],
                                    'candidate':[{'fact_id':d['fact_id'],'text_hash':digest(d['text'])} for d in parts]}
            docs.extend(d['text'] for d in parts);owners.extend([cid]*len(parts))
        for query in queries:
            for start in range(0,len(docs),32):tasks.append((concept,query['text'],docs[start:start+32],owners[start:start+32]))
    scores=defaultdict(list)
    async def run(task):
        concept,query,docs,owners=task
        values=await providers.rerank(query,docs)
        return concept,owners,values
    for start in range(0,len(tasks),settings.concurrency):
        batch=tasks[start:start+settings.concurrency]
        # Finish the wave before propagating a failure; no background calls leak into the next job.
        results=await asyncio.gather(*(run(t) for t in batch),return_exceptions=True)
        for result in results:
            if isinstance(result,BaseException):raise result
            concept,owners,values=result
            for cid,value in zip(owners,values):scores[cid,concept].append(value)
        if progress:progress(.1+.14*min(start+len(batch),len(tasks))/max(len(tasks),1),f'证据重排 {min(start+len(batch),len(tasks))}/{len(tasks)}')
    output=[]
    # The question's own conditions (primary) lead the initial order; background
    # similarity (support) is recorded separately and cannot outrank a primary match.
    primary=[concept for concept in focus if (priorities or {}).get(concept)=='primary']
    support=[concept for concept in focus if concept not in primary]
    for item in selected:
        cid=item['case_id'];by_problem={concept:max(scores.get((cid,concept),[0])) for concept in focus}
        def mean(concepts):return round(sum(by_problem[c] for c in concepts)/len(concepts),6) if concepts else None
        output.append({**item,'rerank_by_problem':by_problem,'rerank_score':sum(by_problem.values())/max(len(focus),1),
                       'rerank_primary_score':mean(primary),'rerank_support_score':mean(support),
                       'rerank_evidence':evidence[cid]})
    if primary:
        output.sort(key=lambda x:(-(x['rerank_primary_score'] if x['rerank_primary_score'] is not None else 0),
                                  -x['rerank_score'],-x['fusion_score'],x['case_id']))
    else:
        output.sort(key=lambda x:(-x['rerank_score'],-x['fusion_score'],x['case_id']))
    return output,{'recalled_cases':len(recalled),'reranked_cases':len(output),'planned_batches':len(tasks),
                   'document_pairs':sum(len(t[2]) for t in tasks),'candidate_ids':[x['case_id'] for x in selected],
                   'primary_concepts':primary,'support_concepts':support,
                   'score_rows':[{'case_id':item['case_id'],'rank':rank,
                                  'score':item['rerank_score'],'by_problem':item['rerank_by_problem'],
                                  'primary_score':item['rerank_primary_score'],
                                  'support_score':item['rerank_support_score']}
                                 for rank,item in enumerate(output,1)],
                   'scope':'代表片段仅用于重排；最终关系与关键事件核验使用完整事实'}
