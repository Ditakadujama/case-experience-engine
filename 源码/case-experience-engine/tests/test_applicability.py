import pytest
from case_experience.applicability import validate_comparison
from case_experience.demo import sample_request, demo_timelines, ANCHOR
from case_experience.engine import model_past, validate_slice, units_from, validate_bundle
from case_experience.models import GroundedApplicability, EvidenceSlice, Bundle
from case_experience.temporal import make_past, BoundaryError
from case_experience.applicability import (current_observation_book,past_observation_book,
    bind_source_selections,SourceCaseSelection)


def check(rows,topics=None):
    req=sample_request()
    req.current_patient_key_context.patient_summary='患者血压121/55mmHg，发热39℃，正在高流量氧疗。'
    case=make_past(next(demo_timelines(1)),ANCHOR)
    payload=model_past(case)
    event=payload['past_state'][0]
    event['text']='去甲肾上腺素持续泵入；发热38.5℃，正在机械通气。'
    event['source_refs'][0]['quote']=event['text']
    for row in rows:
        if row.get('past_observation'):row.setdefault('past_event_ref',event['event_id'])
    item=GroundedApplicability(case_id=case.case_id,topic_comparisons=rows)
    return validate_comparison(item,req,payload,topics or [r['topic'] for r in rows])


def test_unknown_pressor_state_is_not_a_negative_or_global_veto():
    result=check([
        {'topic':'升压药使用','relation':'UNKNOWN','current_observation':'',
         'past_observation':'去甲肾上腺素持续泵入','reason':'当前患者未使用，历史使用'},
        {'topic':'发热','relation':'MATCH','current_observation':'发热39℃',
         'past_observation':'发热38.5℃','reason':'合成来源绑定检查'}])
    assert result.usable and not result.fatal_mismatch
    assert result.topic_comparisons[0].relation=='UNKNOWN'
    assert '当前患者未使用' not in result.model_dump_json()
    assert '信息未知' in result.important_differences[0]


@pytest.mark.parametrize('relation',['MATCH','MISMATCH'])
def test_absent_current_record_cannot_be_match_or_conflict(relation):
    with pytest.raises(BoundaryError,match='两侧明确原文'):
        check([{'topic':'升压药使用','relation':relation,'past_observation':'去甲肾上腺素持续泵入'}])


def test_normal_pressure_cannot_stand_in_for_pressor_status():
    with pytest.raises(BoundaryError,match='正常血压'):
        check([{'topic':'升压药使用','relation':'MISMATCH','current_observation':'血压121/55mmHg',
                'past_observation':'去甲肾上腺素持续泵入'}])


@pytest.mark.parametrize('quote',['未使用升压药','未来将停止使用升压药'])
def test_unobserved_current_negative_or_question_text_cannot_be_cited(quote):
    with pytest.raises(BoundaryError,match='逐字引用'):
        check([{'topic':'升压药使用','relation':'MISMATCH','current_observation':quote,
                'past_observation':'去甲肾上腺素持续泵入'}])


def test_cross_case_or_future_reference_cannot_be_cited():
    with pytest.raises(BoundaryError,match='历史状态引用'):
        check([{'topic':'发热','relation':'MATCH','current_observation':'发热39℃',
                'past_observation':'发热38.5℃','past_event_ref':'ANOTHER_PATIENT_FUTURE'}])


def test_partial_match_retains_only_supported_topic_and_missing_topics_unknown():
    result=check([
        {'topic':'发热','relation':'MATCH','current_observation':'发热39℃','past_observation':'发热38.5℃'},
        {'topic':'呼吸支持','relation':'MISMATCH','current_observation':'正在高流量氧疗','past_observation':'正在机械通气'}],
        ['发热','呼吸支持','升压药使用'])
    assert result.usable
    assert {c.topic for c in result.topic_comparisons if c.relation=='MATCH'}=={'发热'}
    assert result.topic_comparisons[-1].relation=='UNKNOWN'


def test_partial_match_cannot_extract_unmatched_project():
    event={'event_id':'FUTURE','kind':'observation','treatment_ref':None,
           'source_refs':[{'source_id':'SOURCE','quote':'实际后续发热记录'}]}
    payload={'past_state':[],'future_events':[event],'comparable_topics':['发热']}
    item=EvidenceSlice(case_id='H',relevant_similarity=[],important_differences=[],limitations=[],
        event_refs=['FUTURE'],source_refs=['SOURCE'],treatment_refs=[],future_trajectory=[{
            'comparison_topic':'升压药使用','text':'停药','event_refs':['FUTURE'],'source_refs':['SOURCE']}])
    with pytest.raises(BoundaryError,match='经验项目未通过'):
        validate_slice(item,payload,{'TRAJECTORY'})
    item.future_trajectory[0].comparison_topic='发热'
    validate_slice(item,payload,{'TRAJECTORY'})


def test_evidence_rejects_event_identifier_used_as_treatment_with_exact_feedback():
    from case_experience.engine import EvidenceReferenceError
    event={'event_id':'EVENT','kind':'observation','treatment_ref':None,
           'source_refs':[{'source_id':'SOURCE','quote':'合成观察记录'}]}
    payload={'past_state':[],'future_events':[event]}
    item=EvidenceSlice(case_id='H',relevant_similarity=[],important_differences=[],limitations=[],
        event_refs=['EVENT'],source_refs=['SOURCE'],treatment_refs=['EVENT'],future_trajectory=[{
            'text':'合成观察','event_refs':['EVENT'],'source_refs':['SOURCE'],'treatment_refs':['EVENT']}])
    with pytest.raises(EvidenceReferenceError) as captured:
        validate_slice(item,payload,{'TRAJECTORY'})
    assert captured.value.details=={'reference_type':'treatment_refs',
        'invalid_refs':['EVENT'],'allowed_refs':[]}
    # Clearing only the top-level list must not hide the invalid claim reference.
    item.treatment_refs=[]
    with pytest.raises(EvidenceReferenceError) as captured:
        validate_slice(item,payload,{'TRAJECTORY'})
    assert captured.value.details['reference_type']=='treatment_refs'
    item.future_trajectory[0].treatment_refs=[]
    validate_slice(item,payload,{'TRAJECTORY'})


@pytest.mark.parametrize('goals',[{'TRAJECTORY'},{'TRAJECTORY','RISK_SIGNAL'}])
def test_evidence_goal_feedback_never_promotes_an_unapproved_project(goals):
    from case_experience.engine import EvidenceGoalError
    event={'event_id':'F','kind':'observation','treatment_ref':None,
           'source_refs':[{'source_id':'S','quote':'合成后续发热记录'}]}
    payload={'past_state':[],'future_events':[event],'comparable_topics':['发热'],
             'topics_by_goal':{'TRAJECTORY':['发热'],'RISK_SIGNAL':[]}}
    item=EvidenceSlice(case_id='H',relevant_similarity=[],important_differences=[],limitations=[],
        event_refs=['F'],source_refs=['S'],treatment_refs=[],risk_signals=[{
            'text':'合成后续发热','comparison_topic':'发热','event_refs':['F'],'source_refs':['S']}])
    with pytest.raises(EvidenceGoalError) as captured:
        validate_slice(item,payload,goals)
    assert captured.value.details['field']=='risk_signals'
    assert captured.value.details['goal']=='RISK_SIGNAL'
    assert captured.value.details['allowed_topics']==[]
    item.future_trajectory=item.risk_signals;item.risk_signals=[]
    validate_slice(item,payload,goals)


def test_bundle_cannot_mix_eligible_topics_in_a_pattern():
    cases=[make_past(t,ANCHOR) for t in demo_timelines(3)]
    units=[{'id':str(n),'case_id':c.case_id,'comparison_topic':'发热' if n!=1 else '呼吸支持'} for n,c in enumerate(cases)]
    bundle=Bundle(case_useful=True,trajectory_branches=[{'text':'混合项目',
        'comparison_topic':'发热','case_ids':[c.case_id for c in cases],'evidence_refs':['0','1','2']}])
    with pytest.raises(BoundaryError,match='混用或遗漏可比项目') as captured:
        validate_bundle(bundle,units,cases,{'TRAJECTORY'})
    details=captured.value.details
    assert details['comparison_topic']=='发热'
    assert details['cited_evidence_topics']=={'0':'发热','1':'呼吸支持','2':'发热'}
    assert details['all_evidence_topics']['1']=='呼吸支持'


def test_bundle_pattern_ignores_units_without_a_topic():
    """An unlabelled evidence unit is not evidence for another project, so it cannot block."""
    cases=[make_past(t,ANCHOR) for t in demo_timelines(2)]
    units=[{'id':'0','case_id':cases[0].case_id,'comparison_topic':'发热'},
           {'id':'1','case_id':cases[1].case_id}]
    bundle=Bundle(case_useful=True,trajectory_branches=[{'text':'同一项目',
        'comparison_topic':'发热','case_ids':[c.case_id for c in cases],'evidence_refs':['0','1']}])
    validate_bundle(bundle,units,cases,{'TRAJECTORY'})


def test_evidence_unit_keeps_source_beyond_old_500_character_cut():
    quote='背景内容'*180+'升压药已停用'
    event={'event_id':'F','source_refs':[{'source_id':'S','quote':quote}]}
    item=EvidenceSlice(case_id='H',relevant_similarity=[],important_differences=[],limitations=[],
        event_refs=['F'],source_refs=['S'],treatment_refs=[],future_trajectory=[{
            'comparison_topic':'升压药使用','text':'升压药已停用','event_refs':['F'],'source_refs':['S']}])
    units=units_from([item],{'H':{'anchor_time':ANCHOR.isoformat(),'past_state':[],'future_events':[event]}})
    assert units[0]['events'][0]['source_refs'][0]['quote']==quote


def test_selected_ids_bind_exact_sources_and_bad_topic_does_not_drop_good_topic():
    req=sample_request()
    req.current_patient_key_context.patient_summary='发热39℃。血压121/55mmHg。'
    payload=model_past(make_past(next(demo_timelines(1)),ANCHOR))
    payload['past_state'][0]['text']='发热38.5℃。去甲肾上腺素持续泵入。'
    payload['past_state'][0]['source_refs'][0]['quote']=payload['past_state'][0]['text']
    current=current_observation_book(req);past=past_observation_book(payload)
    qfever=next(k for k,v in current.items() if '发热39℃' in v['text'])
    qpressure=next(k for k,v in current.items() if '血压121/55' in v['text'])
    hfever=next(k for k,v in past.items() if '发热38.5℃' in v['text'])
    hpressor=next(k for k,v in past.items() if '去甲' in v['text'])
    item=SourceCaseSelection(case_id=payload['case_id'],topic_comparisons=[
        {'topic':'发热','relation':'MATCH','current_observation_ref':qfever,'past_observation_ref':hfever},
        {'topic':'升压药使用','relation':'MISMATCH','current_observation_ref':qpressure,'past_observation_ref':hpressor}])
    checked,errors=bind_source_selections(item,req,payload,['发热','升压药使用'],current,past)
    assert checked.usable
    assert checked.topic_comparisons[0].current_observation==current[qfever]['text']
    assert checked.topic_comparisons[0].past_observation==past[hfever]['text']
    assert checked.topic_comparisons[1].relation=='UNKNOWN'
    assert len(errors)==1 and errors[0]['topic']=='升压药使用'
    item.topic_comparisons[1].past_observation_ref='ANOTHER_CASE_REF'
    checked,errors=bind_source_selections(item,req,payload,['发热','升压药使用'],current,past)
    assert checked.usable and checked.topic_comparisons[1].relation=='UNKNOWN'
    assert '不属于该病例' in errors[0]['error']

    item.topic_comparisons.append(item.topic_comparisons[0])
    checked,errors=bind_source_selections(item,req,payload,['发热','升压药使用'],current,past)
    assert not checked.usable
    assert [row.topic for row in checked.topic_comparisons]==['发热','升压药使用']
    assert checked.topic_comparisons[0].relation=='UNKNOWN'
    assert errors[0]=={'topic':'发热','error':'可比性项目重复，待重新核验'}

    item.topic_comparisons[1].topic='模型新增项目'
    with pytest.raises(BoundaryError,match='不在给定范围'):
        bind_source_selections(item,req,payload,['发热','升压药使用'],current,past)


def test_current_observation_ids_do_not_expose_question_or_future_records():
    req=sample_request('问题中虚构：已停用升压药')
    book=current_observation_book(req)
    assert book and all('已停用升压药' not in item['text'] for item in book.values())
    req.current_patient_key_context.recent_course='[FUTURE 2026-01-03T00:00:00+08:00 后续]\n已停用升压药'
    with pytest.raises(BoundaryError,match='截止'):current_observation_book(req)


@pytest.mark.parametrize(('condition','relation'), [
    ('肾功能阶段','MISMATCH'), ('RRT适用条件','MISMATCH'),
    ('RRT禁忌状态','MISMATCH'), ('当前器官支持','MISMATCH'),
    ('治疗决策阶段','MISMATCH'), ('既往治疗反应','MISMATCH'),
    ('关键支持状态','UNKNOWN'), ('当前禁忌状态','UNKNOWN'),
    ('历史肾功能','UNKNOWN'), ('历史治疗阶段',None),
])
def test_infection_match_does_not_authorize_crrt(condition, relation):
    from case_experience.applicability import enforce_requirements
    from case_experience.models import Applicability, Plan, TopicComparison

    plan = Plan(need_case_experience=True, task_description='合成可比性检查',
                case_goals=['DIAGNOSTIC_CLUE','TREATMENT_PATH'],
                focus=['感染线索','CRRT治疗路径'], case_utility_query='合成检查',
                comparison_requirements=[
                    dict(topic='感染线索', goals=['DIAGNOSTIC_CLUE'],
                         required_topics=['感染线索'], reason='独立的诊断项目'),
                    dict(topic='CRRT治疗路径', goals=['TREATMENT_PATH'],
                         required_topics=[condition], reason='该情景要求单独核验')])
    rows = [TopicComparison(topic=topic, relation='MATCH') for topic in plan.focus]
    if relation is not None:
        rows.append(TopicComparison(topic=condition, relation=relation))
    source_checked = Applicability(case_id='H', usable=True,
        question_relevant_similarity=[], important_differences=[], fatal_mismatch=False,
        fatal_mismatch_reason='', topic_comparisons=rows)
    result = enforce_requirements(source_checked, plan)
    assert result.usable
    assert result.eligible_topics == ['感染线索']
    assert result.topic_blocks['CRRT治疗路径'] == [f'{condition}：{relation or "UNKNOWN"}']
    assert result.topic_comparisons[1].relation == 'MATCH'


def test_diagnostic_topic_cannot_authorize_a_treatment_claim():
    payload = {'past_state': [], 'future_events': [], 'comparable_topics': ['感染线索'],
               'topics_by_goal': {'DIAGNOSTIC_CLUE': ['感染线索'], 'TREATMENT_PATH': []}}
    item = EvidenceSlice(case_id='H', relevant_similarity=[], important_differences=[],
        limitations=[], event_refs=[], source_refs=[], treatment_refs=[],
        treatment_path=[{'comparison_topic':'感染线索','text':'合成治疗记录',
                         'event_refs':['F'],'source_refs':['S']}])
    with pytest.raises(BoundaryError, match='未获准用于该经验类型'):
        validate_slice(item, payload, {'TREATMENT_PATH','DIAGNOSTIC_CLUE'})


@pytest.mark.parametrize('relation', ['MATCH', 'MISMATCH', 'UNKNOWN', None])
def test_reciprocal_requirements_check_every_distinct_source_condition(relation):
    from case_experience.applicability import enforce_requirements
    from case_experience.models import Applicability, Plan, TopicComparison

    plan = Plan(need_case_experience=True, task_description='互相关联的当前条件',
        case_goals=['TRAJECTORY'], focus=['呼吸衰竭', '机械通气'],
        case_utility_query='合成条件闭包检查', comparison_requirements=[
            dict(topic='呼吸衰竭', goals=['TRAJECTORY'],
                 required_topics=['机械通气'], reason='需相同支持状态'),
            dict(topic='机械通气', goals=['TRAJECTORY'],
                 required_topics=['呼吸衰竭', '氧合状态'], reason='需核验呼吸及氧合状态')])
    rows = [TopicComparison(topic=topic, relation='MATCH') for topic in plan.focus]
    if relation is not None:
        rows.append(TopicComparison(topic='氧合状态', relation=relation))
    checked = Applicability(case_id='H', usable=True, topic_comparisons=rows,
        question_relevant_similarity=[], important_differences=[],
        fatal_mismatch=False, fatal_mismatch_reason='')
    result = enforce_requirements(checked, plan)
    assert result.usable is (relation == 'MATCH')
    if relation == 'MATCH':
        assert result.eligible_topics == plan.focus
        assert result.topic_blocks == {}
    else:
        assert result.eligible_topics == []
        assert result.topic_blocks == {
            topic: ['氧合状态：' + (relation or 'UNKNOWN')] for topic in plan.focus}
        assert result.fatal_mismatch is (relation == 'MISMATCH')


def test_prerequisite_does_not_import_conditions_for_another_goal():
    from case_experience.applicability import enforce_requirements
    from case_experience.models import Applicability, Plan, TopicComparison

    plan = Plan(need_case_experience=True, task_description='合成条件核验',
        case_goals=['TRAJECTORY', 'TREATMENT_PATH'], focus=['机械通气', '撤机路径'],
        case_utility_query='合成条件核验', comparison_requirements=[
            dict(topic='机械通气', goals=['TRAJECTORY'],
                 required_topics=['既往氧合趋势'], reason='观察病程'),
            dict(topic='撤机路径', goals=['TREATMENT_PATH'],
                 required_topics=['机械通气','撤机时氧合状态'], reason='核实治疗条件')])
    rows = [TopicComparison(topic=topic, relation='MATCH')
            for topic in ['机械通气','撤机路径','撤机时氧合状态']]
    checked = Applicability(case_id='H', usable=True, topic_comparisons=rows,
        question_relevant_similarity=[], important_differences=[],
        fatal_mismatch=False, fatal_mismatch_reason='')
    assert enforce_requirements(checked, plan).eligible_topics == ['撤机路径']


def test_aggregate_feedback_identifies_field_and_eligible_evidence():
    from case_experience.engine import aggregation_reference_contract, AggregationReferenceError
    cases=[make_past(t,ANCHOR) for t in demo_timelines(3)]
    units=[{'id':str(index),'case_id':case.case_id,'comparison_topic':'发热','category':'future_trajectory'}
           for index,case in enumerate(cases)]
    goals={'TRAJECTORY','DIAGNOSTIC_CLUE'}
    contract=aggregation_reference_contract(units,goals)
    assert contract['diagnostic_patterns']==[]
    assert contract['trajectory_branches']==['0','1','2']
    pattern={'comparison_topic':'发热','text':'合成陈述','case_ids':[case.case_id for case in cases],
             'evidence_refs':['0','1','2']}
    bundle=Bundle(case_useful=True,diagnostic_patterns=[pattern])
    with pytest.raises(AggregationReferenceError) as captured:
        validate_bundle(bundle,units,cases,goals)
    assert captured.value.details=={'field':'diagnostic_patterns',
        'invalid_evidence_refs':['0','1','2'],'allowed_evidence_refs':[]}
    bundle.diagnostic_patterns=[]
    # A corrected diagnostic field remains empty; valid trajectory citations pass.
    from case_experience.models import Pattern
    bundle.trajectory_branches=[Pattern.model_validate(pattern)]
    validate_bundle(bundle,units,cases,goals)


def test_aggregate_requires_citations_and_labels_small_samples():
    from case_experience.engine import AggregationCoverageError, aggregation_coverage_contract
    cases=[make_past(t,ANCHOR) for t in demo_timelines(3)]
    units=[{'id':str(i),'case_id':case.case_id,'comparison_topic':'发热',
            'category':'future_trajectory'} for i,case in enumerate(cases)]
    goals={'TRAJECTORY'}
    contract=aggregation_coverage_contract(units,goals)
    assert contract['minimum_distinct_cited_patients']==1
    assert contract['eligible_evidence_by_case']=={case.case_id:[str(i)] for i,case in enumerate(cases)}
    bundle=Bundle(case_useful=True,trajectory_branches=[{
        'comparison_topic':'发热','text':'仅两例的合成观察',
        'case_ids':[case.case_id for case in cases[:2]],'evidence_refs':['0','1']}])
    validate_bundle(bundle,units,cases,goals)
    assert '个案观察' in bundle.limitations[0]
    empty=Bundle(case_useful=True)
    with pytest.raises(AggregationCoverageError) as captured:
        validate_bundle(empty,units,cases,goals)
    assert captured.value.details['actual_distinct_cited_patients']==0
    assert empty.case_evidence_units==[]
    empty.case_useful=False
    validate_bundle(empty,units,cases,goals)
    assert len(empty.case_evidence_units)==3
