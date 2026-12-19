import importlib.util
import sys
from pathlib import Path

SCRIPTS=Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0,str(SCRIPTS))
spec=importlib.util.spec_from_file_location('trajectory3',SCRIPTS/'run_trajectory3_pilot.py')
pilot=importlib.util.module_from_spec(spec);spec.loader.exec_module(pilot)


def test_partial_improvement_is_scored_and_duplicate_cannot_double_count():
    gold=[{'id':'g1','event_date':'2026-01-04'},{'id':'g2','event_date':'2026-01-05'},{'id':'g3','event_date':'2026-01-06'}]
    a=[{'prediction_index':0,'classification':'MATCH','gold_event_ids':['g1']}]
    b=[*a,{'prediction_index':1,'classification':'MATCH','gold_event_ids':['g2']}]
    assert pilot.score(gold,b)['f1']>pilot.score(gold,a)['f1']
    duplicate=[*a,{'prediction_index':1,'classification':'MATCH','gold_event_ids':['g1']}]
    assert pilot.score(gold,duplicate)['tp']==1
    assert pilot.score(gold,duplicate)['fp']==1


def test_unobserved_is_neither_hit_nor_asserted_false_and_failure_scores_zero():
    gold=[{'id':'g1','event_date':'2026-01-04'}]
    unknown=[{'prediction_index':0,'classification':'UNOBSERVED','gold_event_ids':[]}]
    score=pilot.score(gold,unknown)
    assert score['f1']==0 and score['unobserved']==1 and score['fp']==0
    assert pilot.score(gold,[],status='UNVERIFIED')['f1']==0


def test_one_to_one_matching_finds_alternative_and_order_is_separate():
    gold=[{'id':'g1','event_date':'2026-01-04'},{'id':'g2','event_date':'2026-01-05'}]
    rows=[{'prediction_index':0,'classification':'MATCH','gold_event_ids':['g1','g2']},
          {'prediction_index':1,'classification':'MATCH','gold_event_ids':['g1']}]
    score=pilot.score(gold,rows)
    assert score['tp']==2 and score['f1']==1
    assert score['order_pairs']==1 and score['order_correct']==0
