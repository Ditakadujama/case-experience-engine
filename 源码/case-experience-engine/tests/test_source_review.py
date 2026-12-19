from case_experience.source_review import combined_source_payload,reconcile_combined_verdict,assertion_time_context


def test_partial_sources_need_joint_review_and_keep_original_document_boundaries():
    spans=[{'id':str(index),'text':'合成原文'} for index in range(6)]
    bindings={str(index):{'record_id':'A' if index<3 else 'B','field':'body','field_sha256':'hash'}
              for index in range(6)}
    judgments=[{'verdict':'PARTIAL','span_ids':['1']},{'verdict':'PARTIAL','span_ids':['4']}]
    payload=combined_source_payload({'id':'C1','text':'合成复合陈述'},judgments,spans,bindings)
    assert [span['id'] for span in payload['original_spans']]==['0','1','2','3','4','5']
    assert 'verdict' not in payload  # Two partial labels do not themselves establish support.
    single=combined_source_payload({'id':'C1'},[judgments[0],{'verdict':'NOT_FOUND','span_ids':[]}],spans,bindings)
    assert single is None
    separated=combined_source_payload({'id':'C1'},[judgments[0],judgments[0]],spans,bindings)
    assert [span['id'] for span in separated['original_spans']]==['0','1','2']


def test_combined_evidence_cannot_silently_remove_an_explicit_contradiction():
    assert reconcile_combined_verdict(['PARTIAL','PARTIAL'],'SUPPORTED')=='SUPPORTED'
    assert reconcile_combined_verdict(['CONTRADICTED','PARTIAL'],'SUPPORTED')=='CONFLICTING_MODEL_JUDGMENTS'
    assert reconcile_combined_verdict(['PARTIAL','PARTIAL'],'NOT_FOUND')=='CONFLICTING_MODEL_JUDGMENTS'
    assert reconcile_combined_verdict(['CONTRADICTED','PARTIAL'],'CONTRADICTED')=='CONTRADICTED'


def test_day_markers_stay_explicit_when_comparing_relative_time_claims():
    unit={'anchor_time':'2026-01-01T00:00:00+08:00','events':[{
        'event_id':'F','occurred_at':'2026-01-02T00:00:00+08:00','relative_days':1,
        'relative_hours':24,'date_precision':'day','time_basis':'summary_event_date'}]}
    context=assertion_time_context(unit)
    assert context['case_anchor_time']==unit['anchor_time']
    assert context['historical_availability']=='UNKNOWN'
    assert context['cited_events'][0]['relative_days']==1
    assert 'relative_hours' not in context['cited_events'][0]
    assert 'execution_at' not in context['cited_events'][0]
    spans=[{'id':'S1','text':'合成原文'}]
    bindings={'S1':{'record_id':'R1','field':'body','field_sha256':'hash'}}
    payload=combined_source_payload({'id':'C1'},[
        {'verdict':'PARTIAL','span_ids':['S1']},{'verdict':'PARTIAL','span_ids':['S1']}],
        spans,bindings,context)
    assert payload['source_context']==context
