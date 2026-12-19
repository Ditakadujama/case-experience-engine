"""Replay one server-side retrospective request and return only stage statuses."""
import json
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import build_opener, ProxyHandler, Request

BASE = 'http://127.0.0.1:8776'
PREFIX = '/case-experience/v1'
opener = build_opener(ProxyHandler({}))


def call(path, body=None, timeout=15):
    request = Request(BASE + path, None if body is None else json.dumps(body).encode(),
                      {'Content-Type':'application/json'})
    with opener.open(request, timeout=timeout) as response:
        return json.load(response)


patients = call(PREFIX+'/patients')['patient_ids']
context = None
attempted = 0
for patient in patients[:12]:
    attempted += 1
    try:
        context = call(PREFIX+'/context/'+quote(patient,safe=''))
        break
    except HTTPError as exc:
        if exc.code not in (404,422):
            raise
if context is None:
    print(json.dumps({'status':'NO_CONTEXT','contexts_attempted':attempted}))
else:
    context.update(doctor_question='参考历史病例，分析与当前状态相关的后续病程分支和风险信号。',
                   timeout_ms=115000, use_case=True)
    response = call(PREFIX+'/answer', context, timeout=245)
    exp = response.get('experience',{})
    diag = exp.get('diagnostics',{})
    fields = ('recalled_count','candidate_count','comparable_count','with_followup_count',
              'matcher_recalled_count','matcher_eligible_cases','applicability_rejected_topic_count')
    print(json.dumps({'contexts_attempted':attempted,'analysis_scope':response.get('analysis_scope'),
        'status':response['status'],'has_answer':bool(response.get('answer')),
        'experience_status':exp.get('status'),'experience_used':exp.get('case_useful'),
        'fixed_knowledge_status':response.get('fixed_knowledge_status'),
        'counts':{key:diag[key] for key in fields if key in diag},
        'timings_ms':exp.get('timings_ms',{}),'trace_id':response.get('trace_id')},indent=2))
