from types import SimpleNamespace
import pytest
from case_experience.applicability import validate_comparison
from case_experience.models import GroundedApplicability, TopicComparison
from case_experience.state_guard import guard_state_match


@pytest.mark.parametrize('topic,now,past,expected', [
    ("肾功能正常","肾功能正常","肾功能异常","MISMATCH"),
    ("意识清楚","神志清楚","意识清楚","MATCH"),
    ("发热","发热","无明显发热","UNKNOWN"),
    ("发热","发热","未明确是否发热","UNKNOWN"),
    ('发热','患者发热','患者无发热','MISMATCH'),
    ('发热','否认发热','体温升高','MISMATCH'),
    ('发热','发热','体温正常','MISMATCH'),
    ('发热','发热','未记录发热','UNKNOWN'),
    ('发热','发热','既往发热，现无发热','UNKNOWN'),
    ('发热','发热','发热，后体温正常','UNKNOWN'),
    ('发热','发热','不能排除发热','UNKNOWN'),
    ('发热','未见发热','无发热','UNKNOWN'),
    ('无发热','未见发热','无发热','MATCH'),
    ('发热','无咳嗽，发热','发热，肾功能正常','MATCH'),
    ('浅昏迷','浅昏迷','中昏迷','MISMATCH'),
    ('中昏迷','中度昏迷','深昏迷','MISMATCH'),
    ('中昏迷','中度昏迷','中昏迷','MATCH'),
    ('中昏迷','中昏迷','浅昏迷转中昏迷','UNKNOWN'),
    ('意识障碍','中昏迷','浅昏迷','MATCH'),
    ('浅昏迷','浅昏迷','神志清楚','MISMATCH'),
    ('意识障碍','意识不清','意识清楚','MISMATCH'),
    ('意识障碍','意识障碍','未见明显意识障碍','MISMATCH'),
    ('肾功能异常','肾功能异常','肾功能正常','MISMATCH'),
    ('肾功能不全','肾功能不全','肾功能未见明显异常','MISMATCH'),
    ('肝功能异常','肝功能异常','肝功能正常','MISMATCH'),
    ('使用升压药','使用升压药','未使用升压药','MISMATCH'),
    ('升压药使用','使用升压药','升压药已停用','MISMATCH'),
    ('升压药使用','使用升压药','拟使用升压药','UNKNOWN'),
    ('升压药使用','使用升压药','未记录升压药使用','UNKNOWN'),
    ('升压药使用','使用升压药','去甲肾上腺素持续泵入','MATCH'),
    ('发热','发热','发热','MATCH'),
    ('呼吸机使用','持续使用呼吸机','已停用呼吸机','MISMATCH'),
    ('双侧瞳孔散大','双侧瞳孔散大','双侧瞳孔正常','MISMATCH'),
    ('双侧瞳孔散大','双侧瞳孔散大','双侧瞳孔等大等圆','UNKNOWN'),
    ('双侧瞳孔散大','双侧瞳孔散大','双侧瞳孔等大','UNKNOWN'),
    ('双侧瞳孔散大','双侧瞳孔散大','双侧瞳孔等圆','UNKNOWN'),
    ('双侧瞳孔散大','双侧瞳孔等大等圆','双侧瞳孔散大','UNKNOWN'),
    # Unrelated same-clause equal pupils must not taint fever or coma.
    ('发热','发热伴双侧瞳孔等大等圆','发热','MATCH'),
    ('意识障碍','浅昏迷伴双侧瞳孔等大等圆','浅昏迷','MATCH'),
    # Bare ventilation terms are not ongoing support evidence.
    ('呼吸机使用','持续使用呼吸机','已停用呼吸机，呼吸支持','MISMATCH'),
    # Incomplete weaning is uncertain, never the opposite state.
    ('呼吸机使用','持续使用呼吸机','脱机失败','UNKNOWN'),
    ('呼吸机使用','持续使用呼吸机','未脱机','UNKNOWN'),
    ('呼吸机使用','未脱机','持续使用呼吸机','UNKNOWN'),
    ('呼吸机使用','撤机失败','脱机失败','UNKNOWN'),
    # Fever polarity regressions.
    ('发热','患者无发热','患者发热','MISMATCH'),
    ('无发热','无发热','发热','MISMATCH'),
    ('无发热','未记录发热','无发热','UNKNOWN'),
    ('发热','发热','体温不高','MISMATCH'),
    ('血管活性药物支持','使用去甲肾上腺素','已停用去甲肾上腺素','MISMATCH'),
])
def test_state_veto(topic,now,past,expected):
    ctx=SimpleNamespace(patient_summary=now,recent_course='',current_key_issues=[],
                        current_treatments=[],organ_support=[])
    request=SimpleNamespace(current_patient_key_context=ctx)
    payload={'past_state':[dict(event_id='e',relative_hours=-1,text=past,source_refs=[dict(quote=past)])]}
    for initial in ('MATCH','MISMATCH','UNKNOWN'):
        row=TopicComparison(topic=topic,current_observation=now,past_observation=past,
                            past_event_ref='e',relation=initial)
        item=GroundedApplicability(case_id='a',topic_comparisons=[row])
        for _ in range(2):
            result=validate_comparison(item,request,payload,[topic])
            assert row.relation == (expected if initial=='MATCH' else initial)
            assert result.usable == (row.relation=='MATCH')
            if initial!=row.relation:
                assert row.model_relation==initial and row.program_correction


@pytest.mark.parametrize('now,past', [
    ('有创通气','无创通气'),
    ('有创通气','已停用有创通气，通气'),
])
def test_ventilation_route_missing_is_unknown(now,past):
    ctx=SimpleNamespace(patient_summary=now,recent_course='',current_key_issues=[],
                        current_treatments=[],organ_support=[])
    request=SimpleNamespace(current_patient_key_context=ctx)
    payload={'past_state':[dict(event_id='e',relative_hours=-1,text=past,source_refs=[dict(quote=past)])]}
    for initial in ('MATCH','MISMATCH','UNKNOWN'):
        row=TopicComparison(topic='机械通气',current_observation=now,past_observation=past,
                            past_event_ref='e',relation=initial)
        item=GroundedApplicability(case_id='a',topic_comparisons=[row])
        result=validate_comparison(item,request,payload,['机械通气'])
        assert row.relation=='UNKNOWN'
        assert result.usable is False
        if initial!='UNKNOWN':
            assert '未明确当前实际气道途径' in row.reason
            assert row.model_relation==initial and row.program_correction


@pytest.mark.parametrize('now,past,expected', [
    ('有创通气','无创通气','MATCH'),
    ('有创通气','已停用有创通气，通气','MISMATCH'),
])
def test_guard_state_match_ventilation_direct(now,past,expected):
    row=TopicComparison(topic='机械通气',current_observation=now,past_observation=past,
                        past_event_ref='e',relation='MATCH')
    guard_state_match(row)
    assert row.relation==expected
    if expected=='MISMATCH':
        assert row.model_relation=='MATCH' and row.program_correction
