from clinical_matcher.trajectory import align, build_frames, relation, unordered_match, problem_comparison


def test_swapped_laterality_cannot_match(make_fact):
    q=[make_fact(concept='无力'),make_fact(concept='疼痛',laterality='right')]
    c=[make_fact(concept='无力',laterality='right'),make_fact(concept='疼痛')]
    a=align(build_frames(q,['无力','疼痛']),build_frames(c,['无力','疼痛']),['无力','疼痛'])
    assert a['coverage']==0 and '侧别不同' in a['conflicts']


def test_stretched_stages_keep_shape_and_report_pace(make_fact):
    q=[make_fact(i,state=s) for i,s in enumerate(['stable','worsening','improving'])]
    c=[make_fact(i,state=s) for i,s in enumerate(['stable','stable','worsening','worsening','improving'])]
    a=align(build_frames(q,['下肢无力']),build_frames(c,['下肢无力']),['下肢无力'])
    assert a['coverage']==1 and a['score']==1 and a['pace']['ratio']==2


def test_order_change_differs_from_unordered_relations(make_fact):
    q=build_frames([make_fact(i,state=s) for i,s in enumerate(['stable','worsening','improving'])],['下肢无力'])
    c=build_frames([make_fact(i,state=s) for i,s in enumerate(['improving','worsening','stable'])],['下肢无力'])
    ordered=align(q,c,['下肢无力'])
    assert ordered['coverage']<1 or ordered['conflicts']
    assert unordered_match(q,c,['下肢无力'])['coverage']==1


def test_critical_treatment_inside_window_cannot_disappear(make_fact):
    q=[make_fact(0,state='stable'),make_fact(2,state='improving')]
    c=q+[make_fact(1,concept='气管插管',kind='treatment',site='',laterality='na',state='started',critical=True)]
    a=align(build_frames(q,['下肢无力']),build_frames(c,['下肢无力']),['下肢无力'])
    assert a['uncovered_critical'] or a['coverage']<1


def test_query_prefix_can_align_to_candidate_subsequence(make_fact):
    q=[make_fact(0,state='stable'),make_fact(1,state='worsening')]
    c=[make_fact(i,state=s) for i,s in enumerate(['resolved','stable','worsening','improving'])]
    a=align(build_frames(q,['下肢无力']),build_frames(c,['下肢无力']),['下肢无力'])
    assert a['coverage']==1 and a['path'][-1]['candidate_stage']==2


def test_negation_missing_site_and_hierarchy_are_distinct(make_fact):
    a=make_fact()
    assert relation(a,make_fact(polarity='absent'))['status']=='conflict'
    assert relation(a,make_fact(laterality='unknown'))['status']=='unknown'
    assert relation(make_fact(site='肺'),make_fact(site='肺下叶'))['status']=='unknown'


def test_equivalent_expression_keeps_relation(make_fact):
    assert relation(make_fact(concept='胸骨后痛',site='胸骨后',laterality='midline'),make_fact(concept='胸骨后疼痛',site='胸骨后',laterality='midline'))['status']=='matched'


def test_conflicting_relation_has_no_speed_ratio(make_fact):
    q=build_frames([make_fact(0),make_fact(1,state='improving')],['下肢无力'])
    c=build_frames([make_fact(0,laterality='right'),make_fact(1,laterality='right',state='improving')],['下肢无力'])
    assert align(q,c,['下肢无力'])['pace']['ratio'] is None


def test_duplicate_notes_do_not_extend_observation(make_fact):
    facts=[make_fact(i,quote='左下肢无力，状态稳定。') for i in range(3)]
    frames=build_frames(facts,['下肢无力'])
    assert len(frames)==1 and frames[0].day==frames[0].end_day
    assert len(frames[0].references)==3


def test_plans_and_historical_events_are_not_current(make_fact):
    assert not build_frames([make_fact(role='planned'),make_fact(role='historical')],['下肢无力'])


def test_multiple_organs_share_one_monotone_path(make_fact):
    q=[];c=[]
    for i in range(3):
        q.extend([make_fact(i,concept='呼吸功能',state=['stable','worsening','improving'][i]),make_fact(i,concept='循环功能',state=['stable','worsening','improving'][i])])
        c.extend([make_fact(i,concept='呼吸功能',state=['stable','worsening','improving'][i]),make_fact(i,concept='循环功能',state=['improving','worsening','stable'][i])])
    a=align(build_frames(q,['呼吸功能','循环功能']),build_frames(c,['呼吸功能','循环功能']),['呼吸功能','循环功能'])
    assert a['coverage']<1
    coords=[(p['query_stage'],p['candidate_stage']) for p in a['path']]
    assert all(x[0]<=y[0] and x[1]<=y[1] for x,y in zip(coords,coords[1:]))


def test_routine_billing_does_not_change_problem_alignment(make_fact):
    from clinical_matcher.retrieval import documents
    facts=[make_fact(0),make_fact(1,state='improving')]
    noisy=facts+[make_fact(i,concept='常规护理收费',kind='treatment',critical=False,quote='常规护理耗材收费。'*500) for i in range(10)]
    assert documents(noisy)==documents(facts)
    frames=build_frames(facts,['下肢无力']);with_noise=build_frames(noisy,['下肢无力'])
    assert align(frames,with_noise,['下肢无力'])['score']==1


def test_problem_identity_does_not_invent_a_missing_trend(make_fact):
    q=[make_fact(i,state='unknown') for i in range(2)]
    c=[make_fact(i+5,state='unknown') for i in range(2)]
    focus=['下肢无力'];a=align(build_frames(q,focus),build_frames(c,focus),focus)
    p=problem_comparison(q,c,a,focus)
    assert p['matched']==p['total']==1 and p['coverage']==1
    assert a['coverage']==0 and a['pace']['ratio'] is None
    assert all(f.state=='unknown' for f in q+c)


def test_problem_identity_keeps_side_negation_and_suspicion_boundaries(make_fact):
    q=[make_fact(state='unknown')];focus=['下肢无力']
    for c in ([make_fact(laterality='right')],[make_fact(polarity='absent')],[make_fact(polarity='suspected')]):
        a=align(build_frames(q,focus),build_frames(c,focus),focus)
        assert problem_comparison(q,c,a,focus)['matched']==0


def test_shared_problem_does_not_erase_opposing_course(make_fact):
    q=[make_fact(state='worsening')];c=[make_fact(state='improving')];focus=['下肢无力']
    a=align(build_frames(q,focus),build_frames(c,focus),focus)
    assert problem_comparison(q,c,a,focus)['matched']==1
    assert a['coverage']==0 and a['conflicts'] and a['pace']['ratio'] is None


def test_problem_comparison_cannot_borrow_outside_the_alignment(make_fact):
    q=[make_fact()];c=[make_fact(0),make_fact(5,concept='其他病症')]
    a={'path':[{'pairs':[{'query_fact':q[0].id,'candidate_fact':c[1].id}]}]}
    assert problem_comparison(q,c,a,['下肢无力'])['matched']==0


def test_measurement_unit_and_kind_changes_remain_distinct_stages(make_fact):
    facts = [
        make_fact(0, concept='乳酸', kind='lab', site='', laterality='na',
                  value=4, unit='mmol/L', measure_type='single'),
        make_fact(1, concept='乳酸', kind='lab', site='', laterality='na',
                  value=4, unit='mg/dL', measure_type='single'),
        make_fact(2, concept='乳酸', kind='lab', site='', laterality='na',
                  value=4, unit='mg/dL', measure_type='range'),
    ]
    frames = build_frames(facts,['乳酸'])
    assert len(frames) == 3
    assert [frame.facts[0].unit for frame in frames] == ['mmol/L','mg/dL','mg/dL']
    assert relation(facts[0],facts[1])['status'] == 'unknown'
    comparison = relation(facts[1],facts[2])
    assert comparison['status'] == 'unknown'
    assert '测量类型不同，未直接比较' in comparison['reasons']
