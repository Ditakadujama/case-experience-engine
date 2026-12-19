"""Check completed normal-answer replay records using server-local originals."""
from collections import Counter
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audit(root):
    protocol = read(root / 'protocol.json')
    corpus = root.parent / protocol['corpus_directory'] / 'cases.private.json'
    assert sha(corpus) == protocol['input_sha256'][str(corpus)]
    expected = {entry['sample']: entry['request'] for entry in read(corpus)}
    selected = protocol['recent_samples']
    if protocol['recent_selection'] == 'explicitly selected frozen corpus entries':
        assert selected and len(set(selected)) == len(selected)
        expected = {sample: expected[sample] for sample in selected}
    assert list(expected) == selected
    counts = Counter()
    models = Counter()
    build_statuses = Counter()
    answer_statuses = Counter()
    saved_plans = protocol.get('saved_plans', {})
    assert set(saved_plans) <= set(expected)
    for path in sorted(root.glob('LQ*_AUTO/result.json')):
        result = read(path)
        sample = result['sample']
        assert path.parent.name == sample + '_AUTO' and result['use_case'] is True
        request = read(path.parent / 'request.json')
        override = protocol['request_timeout_override_ms']
        assert request == {
            **expected[sample], 'request_id': 'RECENT_' + path.parent.name,
            'plan_token': None, 'use_case': True,
            'timeout_ms': expected[sample]['timeout_ms'] if override is None else override,
        }
        counts['completed'] += 1
        if 'error_type' in result:
            counts['runner_errors'] += 1
            continue
        output = read(path.parent / 'answer.private.json')
        trace = root / 'traces' / output['trace_id']
        assert output['request_id'] == request['request_id']
        assert read(trace / '00_original_question.json') == request
        assert read(trace / 'answer_response.json') == output
        assert read(trace / '09_fixed_knowledge.json') == []
        if sample in saved_plans:
            plan_source = Path(saved_plans[sample])
            plan_hash = protocol['input_sha256'][str(plan_source)]
            assert sha(plan_source) == plan_hash
            assert read(trace / 'replay_saved_plan.json') == {'source_sha256': plan_hash}
            assert read(trace / '01_case_plan.json') == read(plan_source)
            assert not any(trace.glob('model_planner_*.json'))
            counts['saved_plans_checked'] += 1
        manifest = read(trace / 'run_manifest.json')
        assert manifest['trace_id'] == trace.name
        for name, digest in manifest['file_sha256'].items():
            assert sha(trace / name) == digest
            counts['trace_file_hashes_checked'] += 1
        final = read(trace / '10_final_input.json')
        assert final['USER_REQUEST'] == request['doctor_question']
        assert final['CURRENT_PATIENT'] == request['current_patient_key_context']
        assert final['QUERY_ANCHOR_TIME'] == request['query_anchor_time']
        assert final['FIXED_KNOWLEDGE'] == []
        supplied = 'CASE_EXPERIENCE' in final
        assert supplied == result.get('experience_supplied', result['enhanced'])
        used = output.get('case_experience_used', supplied)
        fallback_file = trace / '10_fallback_input.json'
        fallback = read(fallback_file) if fallback_file.is_file() else None
        if fallback is not None:
            assert supplied and not used
            assert fallback == {key: value for key, value in final.items() if key != 'CASE_EXPERIENCE'}
        experience = output['experience']
        assert supplied == (experience['status'] == 'READY' and experience['case_useful'])
        if supplied:
            assert final['CASE_EXPERIENCE'] == experience['case_experience_bundle']
            counts['case_supplied'] += 1
        validated = {}
        for stage in ('reasoner', 'guard'):
            validated[stage] = []
            for call_path in trace.glob(f'model_{stage}_*.json'):
                call = read(call_path)
                if 'messages' not in call:
                    continue
                wire = call['messages'][1]['content']
                assert hashlib.sha256(wire.encode()).hexdigest() == call['encoded_input_sha256']
                payload = json.loads(wire)
                if stage == 'guard' and supplied and 'FIXED_KNOWLEDGE_STATUS' not in payload:
                    bundle = final['CASE_EXPERIENCE']
                    assert payload == {
                        **{key: value for key, value in final.items()
                           if key not in ('FIXED_KNOWLEDGE_STATUS', 'FIXED_KNOWLEDGE_LIMITATIONS',
                                          'FIXED_KNOWLEDGE_SOURCES', 'CASE_EXPERIENCE')},
                        'CASE_EXPERIENCE': {'case_evidence_units': bundle['case_evidence_units']},
                        'DRAFT': {key: value for key, value in bundle.items() if key != 'case_evidence_units'},
                    }
                    assert call['status'] == 'validated'
                    assert call['output'] == read(trace / 'bundle_guard.json')
                    assert not any(call['output'].values())
                    counts['bundle_guard_inputs_checked'] += 1
                    continue
                expected_input = fallback if fallback is not None and 'CASE_EXPERIENCE' not in payload else final
                assert all(payload[key] == value for key, value in expected_input.items())
                counts['model_inputs_checked'] += 1
                if call['status'] == 'validated':
                    raw = call['raw_response']['choices'][0]['message']['content']
                    if stage == 'reasoner':
                        assert call['output'] == {'answer': raw}
                    else:
                        raw = raw.strip()
                        if raw.startswith('```'):
                            raw = raw.split('\n', 1)[1].rsplit('```', 1)[0]
                        assert call['output'] == json.loads(raw)
                    validated[stage].append((payload, call['output']))
                    models[(stage, call['model_name'], call['raw_response'].get('model'))] += 1
        status = output['status']
        assert status == result['answer_status'] and experience['status'] == result['build_status']
        answer_statuses[status] += 1
        build_statuses[experience['status']] += 1
        if status in ('READY', 'UNVERIFIED'):
            corrected = output['corrected']
            draft = read(trace / ('11_corrected_draft_answer.json' if corrected else '11_draft_answer.json'))
            guard = read(trace / ('12_guard_after_correction.json' if corrected else '12_guard.json'))
            reasoner_payload = final
            if corrected:
                feedback = read(trace / '12_guard.json')
                missing_path = trace / 'answer_case_citation_rejections.json'
                if missing_path.is_file():
                    feedback = {**feedback, 'case_fact_unsupported': True,
                                'case_ids_missing_evidence_unit_citations': read(missing_path)['case_ids']}
                original_path = trace / 'answer_original_fact_rejections.json'
                if original_path.is_file():
                    issues = read(original_path)
                    feedback = {**feedback, 'case_fact_unsupported': True}
                    if 'evidence_ids' in issues:
                        feedback['originally_unsupported_case_evidence'] = issues['evidence_ids']
                    if 'claims' in issues:
                        feedback['originally_unsupported_case_claims'] = issues['claims']
                reasoner_payload = {
                    **final, 'DRAFT': read(trace / '11_draft_answer.json')['answer'],
                    'GUARD_ERRORS': feedback,
                }
            assert (reasoner_payload, draft) in validated['reasoner']
            assert ({**final, 'DRAFT': draft['answer']}, guard) in validated['guard']
            rejected = any((trace / name).is_file() for name in (
                'answer_case_citation_rejections_after_correction.json',
                'answer_original_fact_rejections_after_correction.json',
            ))
            if fallback is not None:
                assert corrected and (any(guard.values()) or rejected)
                draft = read(trace / '11_fallback_draft_answer.json')
                guard = read(trace / '12_fallback_guard.json')
                assert (fallback, draft) in validated['reasoner']
                assert ({**fallback, 'DRAFT': draft['answer']}, guard) in validated['guard']
                rejected = any((trace / name).is_file() for name in (
                    'answer_fallback_original_fact_rejections.json', 'answer_fallback_case_rejections.json',
                ))
            assert (not any(guard.values()) and not rejected) == (status == 'READY')
        if status == 'READY':
            assert read(trace / '13_final_answer.json') == draft
            assert output['answer'] == draft['answer']
            counts['published_case_enhanced' if used else 'published_without_case'] += 1
        else:
            assert output['answer'] is None
            counts['answer_withheld'] += 1
    return {
        'status': 'VERIFIED_COMPLETED_RECORDS',
        'planned': len(expected), 'counts': dict(counts),
        'answer_statuses': dict(answer_statuses), 'build_statuses': dict(build_statuses),
        'validated_model_calls': [
            {'stage': stage, 'requested': requested, 'returned': returned, 'calls': count}
            for (stage, requested, returned), count in models.items()
        ],
        'clinical_validation': False,
    }


if __name__ == '__main__':
    print(json.dumps(audit(Path(REPLAY_ROOT))))
