"""Explicit synthetic fixtures, never used by live mode or as a model fallback."""
from datetime import datetime, timedelta, timezone
from .models import Timeline, Event, SourceRef, Context, ContextSource, BuildRequest

ANCHOR=datetime(2026,1,1,8,tzinfo=timezone.utc)


def sample_request(question='为什么乳酸持续偏高，后续需要关注哪些病程变化？'):
    return BuildRequest(query_patient_id='SYNTHETIC_CURRENT',query_anchor_time=ANCHOR,doctor_question=question,
        current_patient_key_context=Context(patient_summary='合成测试：循环支持期间乳酸持续偏高，尿量减少。',
            current_key_issues=['乳酸持续偏高','尿量减少'],current_treatments=['循环支持'],organ_support=['血管活性支持'],
            source_metadata={key:ContextSource(source_id='synthetic-'+key,available_time=ANCHOR,
                version='synthetic-v1',time_basis='synthetic') for key in ('patient_summary','recent_course','current_structured_state')}),
        fixed_knowledge=['工程演示未接入指南检索；不能用于真实诊疗。'])


def demo_timelines(count=100):
    for i in range(count):
        case_id=f'SYN_{i:03d}'
        def event(name,hours,kind,text,treatment=None):
            eid=f'{case_id}_{name}'
            return Event(event_id=eid,occurred_at=ANCHOR+timedelta(hours=hours),available_at=ANCHOR+timedelta(hours=hours),
                kind=kind,text=text,treatment_ref=treatment,clinical_phase='合成观察阶段',time_basis='source_timestamp',
                source_refs=[SourceRef(source_id=eid+'_src',version='synthetic-v1',record_id=eid,field='synthetic_note',quote=text)])
        events=[event('past',0,'observation','合成测试：循环支持期间乳酸持续偏高，尿量减少。'),
                event('future',24,'observation','合成观察：指标下降、状态趋稳。' if i%2==0 else '合成观察：指标继续升高、状态波动。')]
        if i%3:
            events.append(event('action',2,'treatment','合成记录：调整原有支持方案。',f'{case_id}_tx'))
        yield Timeline(case_id=case_id,patient_id=f'SYN_PATIENT_{i:03d}',dataset='synthetic',
                       provenance_kind='original_timestamped',complete_through=ANCHOR+timedelta(hours=30),events=events)


class DemoModels:
    """Scripted test double. It makes no claims of clinical semantic ability."""
    async def rerank(self,query,cases,trace):
        result=[]
        for rank,c in enumerate(cases,1):
            d=c.model_copy(deep=True);d.original_rank=c.rank;d.rank=rank;d.rerank_score=float(len(cases)-rank);result.append(d)
        trace.save('demo_rerank',{'synthetic':True,'cases':result})
        return result

    async def call(self,stage,payload,schema,trace,reasoner=False,compact_json=False):
        question=payload.get('USER_REQUEST','')
        if stage=='planner':
            need=not any(word in question for word in ['总结','交班','查询','什么是','护理记录摘要'])
            goals=['TRAJECTORY'] if need else []
            if need and any(word in question for word in ['治疗','方案','调整','复盘']): goals.append('TREATMENT_PATH')
            value={'need_case_experience':need,'task_description':'合成流程演示，不作临床判断','case_goals':goals,
                   'focus':['乳酸持续偏高','尿量减少'],
                   'comparison_requirements':[{'topic':topic,'required_topics':[topic],'goals':goals,'reason':'合成流程检查'} for topic in ('乳酸持续偏高','尿量减少')] if need else [],'case_utility_query':'循环支持期间乳酸持续偏高，尿量减少。','time_horizons':[]}
        elif stage=='applicability':
            current=payload['CURRENT_PATIENT']['observations'][0]['ref']
            value={'cases':[{'case_id':c['case_id'],'topic_comparisons':[
                {'topic':payload['comparison_topics'][0],'relation':'MATCH',
                 'current_observation_ref':current,'past_observation_ref':c['past_observations'][0]['ref'],
                 'reason':'合成流程测试，不作临床判断'}]}
                for c in payload['cases']]}
        elif stage=='evidence':
            results=[]
            for c in payload['cases']:
                future=[e for e in c['future_events'] if e['kind']=='observation']
                claims=[{'text':e['text'],'event_refs':[e['event_id']],'source_refs':[r['source_id'] for r in e['source_refs']],'treatment_refs':[],
                         'comparison_topic':c['comparable_topics'][0]} for e in future]
                results.append({'case_id':c['case_id'],'relevant_similarity':['合成初始状态一致'],'important_differences':['合成数据'],
                    'future_trajectory':claims,'limitations':['不能用于临床判断'],'event_refs':[e['event_id'] for e in future],
                    'source_refs':[r['source_id'] for e in future for r in e['source_refs']],'treatment_refs':[]})
            value={'cases':results}
        elif stage=='decision_points':
            value={'points':[{'id':'D1','question':'合成演示：历史是否记录支持调整？'}]}
        elif stage=='episodes':
            eps=[]
            for c in payload['cases']:
                action=next((e for e in c['future_events'] if e['kind']=='treatment'),None)
                for p in payload['decision_points']['points']:
                    eps.append({'case_id':c['case_id'],'decision_point_id':p['id'],'comparable':True,
                        'comparison_topic':c['comparable_topics'][0],
                        'state_at_anchor':'合成初始状态','action_category':'OTHER' if action else 'DEFER_OR_NONE',
                        'action':action['text'] if action else '未见记录，不能证明未实施','action_event_ref':action['event_id'] if action else None,
                        'decision_documented':False,'documented_reason':'','co_intervention_refs':[],'next_major_action_ref':None,
                        'source_refs':[r['source_id'] for r in action['source_refs']] if action else []})
            value={'episodes':eps}
        elif stage=='aggregate':
            units=payload['evidence_units']; groups={}
            for u in units: groups.setdefault(u['text'],[]).append(u)
            patterns=[{'text':text,'case_ids':sorted({u['case_id'] for u in us}),'evidence_refs':[u['id'] for u in us],
                       'comparison_topic':us[0].get('comparison_topic','')} for text,us in groups.items()]
            contrast=[]
            if len(patterns)>=2:
                a,b=patterns[:2]; ids=set(a['case_ids']+b['case_ids'])
                contrast=[{'comparison_topic':a['comparison_topic'],'branch_a':a['text'],'branch_b':b['text'],'branch_a_case_ids':a['case_ids'],'branch_b_case_ids':b['case_ids'],
                          'shared_pre_anchor_features':['合成初始状态一致'],'different_pre_anchor_features':[],
                          'possible_discriminators':['测试数据没有提供可区分因素，不能推断'],
                          'pre_anchor_event_refs':[k for k in payload['pre_anchor_ref_map'] if k.split('/')[0] in ids],
                          'branch_evidence_refs':a['evidence_refs']+b['evidence_refs']}]
            value={'case_useful':True,'trajectory_branches':patterns,'contrastive_patterns':contrast,
                   'important_differences':['所有内容来自合成脚本，不能用于诊療或判断模型质量。'],
                   'missing_discriminating_information':['真实原始病历和临床专家评价']}
        elif stage=='original_fact_guard':
            value={'unsupported':False}
        elif stage=='guard':
            value={k:False for k in schema.model_fields}
        elif stage=='reasoner':
            units=payload.get('CASE_EXPERIENCE',{}).get('case_evidence_units',[])
            experience=(f'经验包包含可追溯的合成后续分支。证据：{units[0]["id"]}。'
                        if units else '此次未加入病例经验。')
            value={'answer':'【合成流程演示】已完成问题处理。'+experience+'此文本是脚本化测试输出，不是模型医学回答。'}
        elif stage=='crosscheck':
            refs=[k for k in payload['SOURCE_EVIDENCE'] if k.startswith('CASE:')][:1]
            value={'summary':'合成演示：病例路线多了历史分支描述，不能据此认定它更正确。',
                'findings':[{'topic':'病例带来的补充','direct_claim':'未加入病例经验。',
                    'enhanced_claim':'经验包包含可追溯的合成后续分支。','assessment':'case_added_hypothesis',
                    'explanation':'仅演示如何核对案例增量；历史分支不构成当前患者的确定结论。','source_refs':refs}],
                'missing_information':['需要真实临床证据和人工复核，脚本结果不评价模型医学能力。']}
        else:
            raise ValueError(stage)
        result=schema.model_validate(value)
        from uuid import uuid4
        trace.save('demo_'+stage+'_'+uuid4().hex[:8],{'model_name':'scripted-demo','model_version':'1','prompt_version':'1.0.0','input':payload,'output':result})
        return result
