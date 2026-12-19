"""Regression checks for silent score corruption found in the live pilot."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import trajectory_scoring as scoring


PREDICTIONS=[dict(prediction_index=0,event='预测肺栓塞进展',category='complication')]
GOLD=[dict(id='g1',event='ECMO膜肺功能下降，需要更换回路',event_date='2026-01-05',
           evidence=[dict(document_id='future',quote='膜肺功能下降，更换ECMO回路。')])]
SOURCE=dict(anchor_time='2026-01-03',observation_end='2026-01-06',
            baseline_documents=[dict(document_id='baseline',text='肌酐已正常。',document_time='2026-01-03',availability_proxy='2026-01-03',category='course',title='病程')],
            documents=[dict(document_id='future',text='膜肺功能下降，更换ECMO回路。',document_time='2026-01-05',availability_proxy='2026-01-05',category='course',title='病程')])


def matched(reason='存在同一核心事件'):
    return dict(comparisons=[dict(prediction_index=0,matches=[dict(gold_event_id='g1',
          prediction_span='肺栓塞进展',gold_span='膜肺功能下降',reason=reason)],no_match_reason='')])


def unmatched():
    return dict(comparisons=[dict(prediction_index=0,matches=[],no_match_reason='血栓进展不是ECMO回路故障。')])


def test_explicit_semantic_denial_cannot_silently_become_match():
    with pytest.raises(ValueError,match='MATCH_REASON_DENIES_MATCH'):
        scoring.validate_comparisons(matched('两者核心事件不同，不匹配。'),PREDICTIONS,GOLD)


def test_independent_disagreement_holds_score_instead_of_zero_or_unknown():
    rows,remaining,holds=scoring.merge_comparisons(matched(),unmatched(),PREDICTIONS,GOLD)
    assert not rows and not remaining and holds[0]['prediction_index']==0
    with pytest.raises(ValueError,match='UNRESOLVED_GRADING'):
        scoring.score_checked(GOLD,dict(status='NEEDS_REVIEW',judgements=rows,review_holds=holds))


def test_invented_span_and_unavailable_target_are_rejected():
    value=matched();value['comparisons'][0]['matches'][0]['prediction_span']='明确膜肺故障'
    with pytest.raises(ValueError,match='MATCH_SPAN_NOT_IN_BOUND_EVENT'):
        scoring.validate_comparisons(value,PREDICTIONS,GOLD)
    value=matched();value['comparisons'][0]['matches'][0]['gold_event_id']='other_patient'
    with pytest.raises(ValueError,match='UNKNOWN_GOLD_EVENT_ID'):
        scoring.validate_comparisons(value,PREDICTIONS,GOLD)


def test_nonincremental_must_use_baseline_and_contradiction_must_use_future():
    for kind,document,quote in [('NON_INCREMENTAL','future','膜肺功能下降'),('CONTRADICTED','baseline','肌酐已正常')]:
        value=dict(judgements=[dict(prediction_index=0,classification=kind,evidence=[dict(document_id=document,quote=quote)],reason='来源核查')])
        with pytest.raises(ValueError,match='QUOTE_NOT_IN_BOUND_ORIGINAL_DOCUMENT'):
            scoring.validate_nonmatches(value,[0],SOURCE)


def test_unknown_is_preserved_and_not_a_hit():
    value=dict(judgements=[dict(prediction_index=0,classification='UNOBSERVED',evidence=[],reason='记录无法确认，未记载不等于未发生。')])
    rows=scoring.validate_nonmatches(value,[0],SOURCE)
    result=scoring.score_checked(GOLD,dict(status='READY',judgements=rows,review_holds=[]))
    assert result['tp']==0 and result['fp']==0 and result['unobserved']==1


def test_explanation_cannot_relabel_a_classification():
    value=dict(judgements=[dict(prediction_index=0,classification='VAGUE',evidence=[],reason='这是一个具体但无法核验的事件，故为UNOBSERVED。')])
    with pytest.raises(ValueError,match='CLASSIFICATION_REASON_INCONSISTENT'):
        scoring.validate_nonmatches(value,[0],SOURCE)


@pytest.mark.parametrize('indexes',[[0,0],[],[1]])
def test_missing_duplicate_or_other_prediction_cannot_pass(indexes):
    with pytest.raises(ValueError,match='PREDICTION_INDEX'):
        scoring.index_rows([dict(prediction_index=i) for i in indexes],[0])


def test_source_gap_blocks_automatic_primary_result():
    class FakeModels:
        s=SimpleNamespace(planner_model='test')
        async def structured(self,stage,prompt,payload,schema,trace,model,max_tokens):
            if stage in ('nonmatch_source_check','independent_source_classification'):
                return schema.model_validate(dict(judgements=[dict(prediction_index=0,classification='GOLD_GAP',
                  evidence=[dict(document_id='future',quote='膜肺功能下降，更换ECMO回路。')],reason='来源存在一个新的关键事件，标签需复核。')]))
            return schema.model_validate(unmatched())
    result=asyncio.run(scoring.score_anonymous(FakeModels(),None,PREDICTIONS,GOLD,SOURCE))
    assert result['status']=='NEEDS_REVIEW' and result['review_holds'][0]['reason']=='SOURCE_LABEL_GAP'
    with pytest.raises(ValueError,match='UNRESOLVED_GRADING'):
        scoring.score_checked(GOLD,result)


@pytest.mark.parametrize(('prediction','target'),[
    ('肺栓塞进展','凝血障碍加重并出血'),
    ('肾功能恢复，肌酐正常化','成功脱机，恢复呼吸肌功能'),
    ('反复肺复张','腹腔积液增多，重新引流'),
    ('ECMO支持时间延长或相关并发症','ECMO膜肺故障，需要更换回路'),
    ('多器官功能衰竭进展或预后不良','病情不平稳，转院继续治疗'),
])
def test_demonstrated_clinical_substitutions_are_held_even_if_models_agree(prediction,target):
    assert scoring.missing_critical_detail(prediction,target)


def test_specific_partial_success_remains_possible():
    assert not scoring.missing_critical_detail('贫血加重，需要输血','消化道再出血，重度贫血加重，反复输血')
    assert not scoring.missing_critical_detail('ECMO支持时间延长','病情迁延，终末仍依赖ECMO并转院')


def test_classifier_disagreement_is_not_silently_excluded_from_precision():
    class FakeModels:
        s=SimpleNamespace(planner_model='test')
        async def structured(self,stage,prompt,payload,schema,trace,model,max_tokens):
            if 'classification' in stage or stage=='nonmatch_source_check':
                kind='UNOBSERVED' if stage=='nonmatch_source_check' else 'VAGUE'
                return schema.model_validate(dict(judgements=[dict(prediction_index=0,classification=kind,evidence=[],reason='需核查具体程度。')]))
            assert all('evidence' not in g for g in payload['gold_events'])
            return schema.model_validate(unmatched())
    result=asyncio.run(scoring.score_anonymous(FakeModels(),None,PREDICTIONS,GOLD,SOURCE))
    assert result['status']=='NEEDS_REVIEW'
    assert not result['judgements']
    assert result['review_holds'][0]['reason']=='INDEPENDENT_SOURCE_CLASSIFIERS_DISAGREE'


def test_unresolved_answer_blocks_four_arm_aggregate(tmp_path,monkeypatch):
    import score_trajectory_experiment as batch
    cases={f'Q{i}':dict(predictions=PREDICTIONS,gold=GOLD,source=SOURCE,generation_status='READY') for i in range(4)}
    identities={f'Q{i}':dict(study_id='patient',arm=arm) for i,arm in enumerate('ABCD')}
    monkeypatch.setattr(batch,'load_cases',lambda _: (cases,identities))
    monkeypatch.setattr(batch,'freeze',lambda *args:None)
    for i in range(4):
        pending=i==0
        batch.pilot.write(tmp_path/'results'/f'Q{i}.json',dict(status='NEEDS_REVIEW' if pending else 'READY',
            judgements=[] if pending else [dict(prediction_index=0,classification='UNOBSERVED',gold_event_ids=[],evidence=[],reason='无法核验')],
            review_holds=[dict(prediction_index=0,reason='DISAGREEMENT')] if pending else [],input_hash=batch.pilot.base.digest(cases[f'Q{i}'])))
    batch.report(tmp_path/'source',tmp_path)
    result=batch.pilot.read(tmp_path/'evaluation.json')
    assert result['status']=='NEEDS_REVIEW' and result['arm_summary'] is None
    assert result['attempted_answers']==4 and result['resolved_answers']==3
    assert len(batch.pilot.read(tmp_path/'evaluator_only/review_queue.json'))==1


def test_generation_failure_is_counted_instead_of_dropped(tmp_path,monkeypatch):
    import score_trajectory_experiment as batch
    cases={f'Q{i}':dict(predictions=PREDICTIONS if i else [],gold=GOLD,source=SOURCE,generation_status='READY' if i else 'FAILED') for i in range(4)}
    identities={f'Q{i}':dict(study_id='patient',arm=arm) for i,arm in enumerate('ABCD')}
    monkeypatch.setattr(batch,'load_cases',lambda _: (cases,identities))
    monkeypatch.setattr(batch,'freeze',lambda *args:None)
    for i in range(4):
        batch.pilot.write(tmp_path/'results'/f'Q{i}.json',dict(status='READY' if i else 'GENERATION_FAILED',
           judgements=[dict(prediction_index=0,classification='UNOBSERVED',gold_event_ids=[],evidence=[],reason='无法核验')] if i else [],review_holds=[],input_hash=batch.pilot.base.digest(cases[f'Q{i}'])))
    batch.report(tmp_path/'source',tmp_path)
    result=batch.pilot.read(tmp_path/'evaluation.json')
    assert result['status']=='READY' and result['resolved_answers']==4
    assert result['arm_summary']['A']['f1']==0
    assert result['rows'][0]['generation_status']=='FAILED'


def test_invalid_comparison_holds_only_its_prediction():
    predictions=[*PREDICTIONS,dict(prediction_index=1,event='预计更换ECMO回路',category='support')]
    invalid=matched()['comparisons'][0]
    invalid['matches'][0]['prediction_span']='不存在的预测原文'
    valid=dict(prediction_index=1,matches=[dict(gold_event_id='g1',prediction_span='更换ECMO回路',gold_span='更换回路',reason='预测了同一回路更换事件。')],no_match_reason='')
    value=dict(comparisons=[invalid,valid])
    rows,remaining,holds=scoring.merge_comparisons(value,value,predictions,GOLD)
    assert [r['prediction_index'] for r in rows]==[1]
    assert holds[0]['prediction_index']==0 and not remaining


def test_wrong_bleeding_site_and_unknown_specificity_cannot_silently_raise_score():
    assert scoring.missing_critical_detail('消化道出血或新发出血事件','结膜及口腔黏膜出血')=='BLEEDING_SITE_SUBSTITUTION'
    assert scoring.ambiguous_unmatched_prediction('呼吸功能恶化或需升级呼吸支持')
    assert not scoring.ambiguous_unmatched_prediction('肺栓塞进展或新发深静脉血栓')


def test_persistence_does_not_prove_new_neurological_deterioration():
    assert scoring.missing_critical_detail('意识水平进一步下降或出现新发局灶性缺损','离院时意识仍未恢复、浅昏迷，需要康复')=='PERSISTENT_DEFICIT_IS_NOT_NEW_DETERIORATION'
    assert not scoring.missing_critical_detail('预计意识不能恢复，需带管康复','离院时意识仍未恢复、浅昏迷，需要康复')


def test_unknown_normalization_citing_already_normal_baseline_requires_review():
    source=dict(baseline_documents=[dict(document_id='base',text='肌酐水平下降至正常')])
    row=dict(classification='UNOBSERVED',evidence=[dict(document_id='base',quote='肌酐水平下降至正常')])
    assert scoring.unknown_repeats_normalization('肌酐回落至正常范围，AKI解除',row,source)
    assert not scoring.unknown_repeats_normalization('出现新发肺栓塞',row,source)
