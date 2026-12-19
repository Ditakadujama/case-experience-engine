from collections import Counter, defaultdict


def _rates(counts):
    denominator=counts['acceptable']+counts['unacceptable']
    return {**dict(counts),'acceptance_denominator':denominator,
        'acceptance':counts['acceptable']/denominator if denominator else None}


def metrics(store):
    feedback={(r['result_id'],r['candidate_id']):r for r in store.all_feedback()}
    groups=defaultdict(Counter);rank_groups=defaultdict(lambda:defaultdict(Counter));status_groups=defaultdict(lambda:defaultdict(Counter))
    for result in store.results(limit=None):
        key=(result['request']['strategy'],result.get('dataset','archive'),result.get('configuration',{}).get('configuration','unknown'))
        counts=groups[key];counts['queries']+=1
        candidates=result['candidates']
        counts['displayed']+=len(candidates)
        if any(c['group']=='strict' for c in candidates):counts['strict_queries']+=1
        elif any(c['group']=='partial' for c in candidates):counts['partial_queries']+=1
        elif candidates:counts['insufficient_queries']+=1
        else:counts['empty_queries']+=1
        reviewed=[]
        for rank,c in enumerate(candidates,1):
            f=feedback.get((result['id'],c['case_id']))
            verdict=f['verdict'] if f else 'unreviewed'
            counts[verdict]+=1;reviewed.append(verdict)
            for bucket in (rank_groups[key][rank],status_groups[key][c['group']]):
                bucket['displayed']+=1;bucket[verdict]+=1
        query_feedback=feedback.get((result['id'],''))
        if (reviewed and 'unreviewed' not in reviewed) or query_feedback:
            counts['fully_reviewed_queries']+=1
            if 'acceptable' in reviewed:counts['queries_with_acceptable']+=1
        else:counts['incompletely_reviewed_queries']+=1
    output=[]
    for key,counts in groups.items():
        strategy,dataset,configuration=key
        output.append({'strategy':strategy,'dataset':dataset,'configuration':configuration,**_rates(counts),
            'query_acceptance':counts['queries_with_acceptable']/counts['fully_reviewed_queries'] if counts['fully_reviewed_queries'] else None,
            'by_rank':{rank:_rates(c) for rank,c in rank_groups[key].items()},
            'by_group':{name:_rates(c) for name,c in status_groups[key].items()}})
    with store.connection() as c:
        failed=c.execute("SELECT COUNT(*) FROM jobs WHERE kind='search' AND status IN ('failed','interrupted')").fetchone()[0]
    return {'strategies':output,'failed_or_interrupted_search_jobs':failed,
        'scope':'统计全部已保存的展示结果，按策略、数据集和配置版本分别计算；不代表全库召回率。无法判断与未评价单列。'}
