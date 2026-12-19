from dataclasses import dataclass, field
from datetime import date, datetime, time
from math import inf
import re
from .models import Fact
from .extract import canonical

CLINICAL_KINDS={'diagnosis','symptom','organ_state'}
STATE_DIRECTION={'worsening':-1,'critical':-1,'improving':1,'resolved':1,'stable':0,'persistent':0}


@dataclass
class Frame:
    day: datetime
    end_day: datetime
    facts: list[Fact]
    references: list[Fact] = field(default_factory=list)


def concept_equal(a,b): return canonical(a)==canonical(b)


def problem_relation(a: Fact,b: Fact):
    """Problem identity without inferring its course from a missing state."""
    if not concept_equal(a.concept,b.concept):return {'cost':1.0,'status':'unrelated','reasons':['病症不同']}
    reasons=[];unknown=[]
    if a.site and b.site and canonical(a.site)!=canonical(b.site):
        if canonical(a.site) in canonical(b.site) or canonical(b.site) in canonical(a.site):unknown.append('部位精细程度不同，不能确认精确对应')
        else:reasons.append('解剖部位不同')
    elif bool(a.site)!=bool(b.site):unknown.append('部位信息不完整')
    elif a.kind=='symptom' and not a.site:unknown.append('症状缺少明确部位')
    lat={'left','right','bilateral','midline'}
    if a.laterality in lat and b.laterality in lat and a.laterality!=b.laterality:reasons.append('侧别不同')
    elif (a.laterality in lat)!=(b.laterality in lat):unknown.append('侧别无法确认')
    if {a.polarity,b.polarity}=={'present','absent'}:reasons.append('存在与否定状态相反')
    elif a.polarity!=b.polarity or a.polarity in {'unknown','suspected'}:unknown.append('事实确定性不一致或不足')
    if reasons:return {'cost':1.0,'status':'conflict','reasons':reasons}
    return {'cost':.35 if unknown else 0.0,'status':'unknown' if unknown else 'matched','reasons':unknown}


def relation(a: Fact,b: Fact):
    problem=problem_relation(a,b)
    if problem['status'] in {'unrelated','conflict'}:return problem
    unknown=list(problem['reasons'])
    cost=0.0
    if 'unknown' in (a.state,b.state):unknown.append('状态变化证据不足')
    if a.state!=b.state:
        da,db=STATE_DIRECTION.get(a.state),STATE_DIRECTION.get(b.state)
        if (da is not None and db is not None and da*db<0) or {a.state,b.state}=={'started','stopped'}:
            return {'cost':1.0,'status':'conflict','reasons':['变化方向或治疗事件相反']}
        cost+=0.25 if da==db and da is not None else 0.45
    if a.severity and b.severity and a.severity!=b.severity:cost+=0.25;unknown.append('程度描述不同')
    if a.value is not None and b.value is not None:
        if a.unit!=b.unit:
            unknown.append('数值单位不同，未直接比较')
        elif a.measure_type!=b.measure_type:
            unknown.append('测量类型不同，未直接比较')
        elif a.measure_type in {'single','endpoint'}:
            cost+=min(0.3,abs(a.value-b.value)/max(abs(a.value),abs(b.value),1)*0.3)
    if unknown:cost=max(cost,0.35)
    return {'cost':min(cost,1.0),'status':'unknown' if unknown else 'matched','reasons':unknown}


def problem_comparison(query_facts,candidate_facts,alignment,focus,extra_concepts=None):
    """Count distinct problems only within the already selected alignment path.

    Course conflicts remain in alignment; a problem correspondence never upgrades
    the temporal coverage, changes a state, or grants strict similarity.
    ``extra_concepts`` names planned conditions whose facts count even when the fact
    kind is a treatment, lab or observation: a requested treatment state must be able
    to reach the comparison instead of disappearing because of its kind.
    """
    extra=set(extra_concepts or ())
    def counted(fact):return fact.kind in CLINICAL_KINDS or fact.concept in extra
    queries={f.id:f for f in query_facts if f.role=='current' and counted(f) and f.polarity!='absent'}
    candidates={f.id:f for f in candidate_facts if f.role=='current' and counted(f)}
    paired={concept:[] for concept in focus}
    seen=set()
    for step in alignment.get('path',[]):
        for pair in step['pairs']:
            q=queries.get(pair['query_fact']);c=candidates.get(pair['candidate_fact'])
            if not q or not c or q.concept not in paired or (q.id,c.id) in seen:continue
            seen.add((q.id,c.id))
            paired[q.concept].append({'query_fact':q.id,'candidate_fact':c.id,**problem_relation(q,c)})
    items=[]
    order={'matched':0,'unknown':1,'conflict':2,'unrelated':3}
    for concept,pairs in paired.items():
        best=min(pairs,key=lambda p:(order[p['status']],p['cost'],p['query_fact'],p['candidate_fact'])) if pairs else None
        items.append({'concept':concept,'status':best['status'] if best else 'missing','evidence':best,
                      'conflicts':[p for p in pairs if p['status']=='conflict'],
                      'uncertainties':sorted({reason for p in pairs if p['status']=='unknown' for reason in p['reasons']})})
    matched=sum(item['status']=='matched' for item in items)
    return {'matched':matched,'total':len(items),'coverage':matched/max(len(items),1),'items':items,
            'scope':'本次对应阶段内的病症、部位、侧别与确定性；不代表变化过程相同'}


def focus_concepts(facts, requested=None):
    available={f.concept for f in facts if f.role=='current' and f.kind in CLINICAL_KINDS and f.polarity!='absent'}
    if requested:
        missing=set(requested)-available
        if missing:raise ValueError('所选临床问题不在查询截止范围内')
        return list(dict.fromkeys(requested))
    scores={}
    for f in facts:
        if f.concept in available:
            scores[f.concept]=scores.get(f.concept,0)+(4 if f.critical else 1)+(2 if f.state in {'worsening','improving','resolved','critical'} else 0)
    return sorted(scores,key=lambda c:(-scores[c],c))[:6]


def build_frames(facts,focus):
    by_day={};seen_quotes={}
    for fact in sorted(facts,key=lambda f:(f.archive_date,f.id)):
        if fact.role!='current':continue
        if fact.concept not in focus and not fact.critical:continue
        # Keep a historical timestamp on its actual day, never on a later mention day.
        day=fact.event_time if fact.event_time and fact.time_precision!='unknown' else datetime.combine(fact.archive_date,time.min)
        key=(fact.concept,fact.evidence.quote)
        copied=key in seen_quotes and seen_quotes[key]!=day
        by_day.setdefault(day,[]).append(fact.model_copy(update={'copied':copied}))
        seen_quotes[key]=day
    frames=[]
    def state_key(fact):
        return (fact.concept,fact.kind,fact.site,fact.laterality,fact.polarity,fact.state,
                fact.severity,fact.value,fact.unit,fact.measure_type,fact.critical,
                fact.time_precision,fact.time_basis)

    def signature(fs):
        return sorted((state_key(fact) for fact in fs),key=repr)
    for day,fs in sorted(by_day.items()):
        # Deduplicate overlapping extraction chunks but retain distinct observations.
        unique={state_key(fact):fact for fact in fs}
        fs=list(unique.values())
        if frames and signature(frames[-1].facts)==signature(fs):
            frames[-1].references.extend(fs)
            if any(not f.copied for f in fs):frames[-1].end_day=day
        else:frames.append(Frame(day,day,fs,list(fs)))
    return frames


def frame_comparison(q,c,focus):
    required=[f for f in q.facts if f.concept in focus or f.critical]
    if not required:return {'cost':1.0,'pairs':[],'unmatched':[],'conflicts':[]}
    pairs=[];missing=[];conflicts=[];costs=[];used=set()
    for a in required:
        choices=[(relation(a,b),b) for b in c.facts if concept_equal(a.concept,b.concept) and b.id not in used]
        if not choices:missing.append(a.id);costs.append(1.0);continue
        r,b=min(choices,key=lambda rb:(rb[0]['cost'],rb[1].id))
        pairs.append({'query_fact':a.id,'candidate_fact':b.id,**r});costs.append(r['cost']);used.add(b.id)
        if r['status']=='conflict':conflicts.extend(r['reasons'])
    # A candidate deterioration within the aligned window cannot disappear for free.
    omitted=[b.id for b in c.facts if b.critical and b.id not in used]
    cost=sum(costs)/len(costs)
    if omitted:cost=min(1.0,cost+0.3)
    return {'cost':cost,'pairs':pairs,'unmatched':missing,'conflicts':sorted(set(conflicts)),'omitted_critical':omitted}


def align(query,candidate,focus,max_repeat=3):
    """Monotone subsequence DTW with bounded consecutive warps and explicit path evidence."""
    if not query or not candidate:return {'available':False,'reason':'缺少可对齐的临床状态','score':0,'coverage':0,'path':[],'conflicts':[],'missing':[]}
    n,m=len(query),len(candidate)
    comparisons=[[frame_comparison(q,c,focus) for c in candidate] for q in query]
    # State (i,j,direction,run). Only prefix/suffix of candidate may be outside the window.
    dp={};back={};cells={}
    for j in range(m):
        key=(0,j,'D',0);dp[key]=comparisons[0][j]['cost'];back[key]=None;cells.setdefault((0,j),set()).add(key)
    for i in range(n):
        for j in range(m):
            keys=list(cells.get((i,j),()))
            for key in keys:
                value=dp[key]
                for ni,nj,d in ((i+1,j+1,'D'),(i+1,j,'V'),(i,j+1,'H')):
                    if ni>=n or nj>=m:continue
                    run=key[3]+1 if d==key[2] else 1
                    if d!='D' and run>max_repeat:continue
                    nr=0 if d=='D' else run
                    target=(ni,nj,d,nr)
                    penalty=0 if d=='D' else .12
                    new=value+comparisons[ni][nj]['cost']+penalty
                    if new<dp.get(target,inf):dp[target]=new;back[target]=key;cells.setdefault((ni,nj),set()).add(target)
    ends=[k for k in dp if k[0]==n-1]
    if not ends:
        return {'available':False,'reason':'限定重复次数内没有可用对齐路径',
                'score':0,'coverage':0,'path':[],'conflicts':[],'missing':[]}
    end=min(ends,key=lambda k:(dp[k],k[1]));path=[];key=end
    while key is not None:
        i,j,_,_=key;r=comparisons[i][j]
        path.append({'query_stage':i,'candidate_stage':j,'query_date':str(query[i].day),'candidate_date':str(candidate[j].day),**r})
        key=back[key]
    path.reverse()
    pairs=[p for step in path for p in step['pairs']]
    required={f.id for q in query for f in q.facts if f.concept in focus or f.critical}
    matched={p['query_fact'] for p in pairs if p['status']=='matched' and p['cost']<=0.35}
    represented={p['candidate_fact'] for p in pairs if p['status']=='matched' and p['cost']<=0.35}
    start_j,end_j=path[0]['candidate_stage'],path[-1]['candidate_stage']
    critical={f.id for c in candidate[start_j:end_j+1] for f in c.facts if f.critical}
    conflicts=sorted({reason for step in path for reason in step['conflicts']})
    missing=sorted(required-matched)
    unknown=[p for p in pairs if p['status']=='unknown']
    qspan=(query[-1].day-query[0].day).total_seconds()/86400
    cspan=(candidate[end_j].day-candidate[start_j].day).total_seconds()/86400
    copied=any(f.copied for x in [*query,*candidate[start_j:end_j+1]] for f in x.facts)
    window=[*query,*candidate[start_j:end_j+1]]
    ambiguous=False
    for frames in (query,candidate[start_j:end_j+1]):
        precision_by_day={}
        for frame in frames:
            for f in frame.facts:precision_by_day.setdefault(frame.day.date(),set()).add(f.time_precision)
        ambiguous |= any('unknown' in kinds or ('minute' in kinds and 'day' in kinds) for kinds in precision_by_day.values())
    precise=not ambiguous and not copied
    comparable=required==matched and not conflicts and not (critical-represented)
    return {'available':True,'score':round(max(0,1-dp[end]/max(len(path),1)),4),
        'coverage':len(matched)/max(len(required),1),'path':path,'conflicts':conflicts,'missing':missing,
        'unknown_pairs':unknown,'uncovered_critical':sorted(critical-represented),'time_ambiguous':ambiguous,
        'query_stages':n,'candidate_stages':end_j-start_j+1,'candidate_window':[str(candidate[start_j].day),str(candidate[end_j].end_day)],
        'pace':{'query_observed_days':qspan,'candidate_observed_days':cspan,'ratio':round(cspan/qspan,2) if comparable and precise and qspan>0 and cspan>0 else None,
                'label':'阶段首次观察间隔；不推断未观察的状态持续时间','uncertain':not precise or not comparable}}


def unordered_match(query,candidate,focus):
    """Ablation: relation evidence without temporal ordering. Never grants strict status."""
    if not query or not candidate:return align(query,candidate,focus)
    q=Frame(query[0].day,query[-1].end_day,[f for x in query for f in x.facts])
    c=Frame(candidate[0].day,candidate[-1].end_day,[f for x in candidate for f in x.facts])
    comparison=frame_comparison(q,c,focus)
    required={f.id for f in q.facts if f.concept in focus or f.critical}
    matched={p['query_fact'] for p in comparison['pairs'] if p['status']=='matched' and p['cost']<=.35}
    return {'available':True,'score':round(1-comparison['cost'],4),'coverage':len(matched)/max(len(required),1),
        'path':[{'query_stage':0,'candidate_stage':0,'query_date':'忽略时间','candidate_date':'忽略时间',**comparison}],
        'conflicts':comparison['conflicts'],'missing':sorted(required-matched),'uncovered_critical':comparison.get('omitted_critical',[]),
        'query_stages':len(query),'candidate_stages':len(candidate),'temporal_check':False}
