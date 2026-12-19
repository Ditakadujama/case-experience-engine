"""Rebind actual duplicate-topic outputs and apply the full prerequisite gate."""
from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, STAGE + '/src')
from case_experience.applicability import SourceCaseSelection, bind_source_selections, enforce_requirements
from case_experience.engine import model_past
from case_experience.models import AnswerRequest, Plan, Timeline
from case_experience.temporal import make_past


def read(path):
    return json.loads(path.read_bytes())


def audit(root):
    counts = Counter()
    for trace in (root / 'traces').iterdir():
        if not (trace / 'answer_response.json').is_file() or not list(trace.glob('applicability_validation_*.json')):
            continue
        request = AnswerRequest.model_validate(read(trace / '00_question.json'))
        timelines = {row['case_id']: row for row in read(trace / 'raw_timelines.json')}
        for path in trace.glob('model_applicability_*.json'):
            call = read(path)
            if call.get('status') != 'validated':
                continue
            wire = call['messages'][1]['content']
            assert hashlib.sha256(wire.encode()).hexdigest() == call['encoded_input_sha256']
            sent = json.loads(wire)
            plan = Plan.model_validate(sent['plan'])
            current = {row['ref']: row for row in sent['CURRENT_PATIENT']['observations']}
            by_case = {row['case_id']: row for row in sent['cases']}
            for raw in call['output']['cases']:
                item = SourceCaseSelection.model_validate(raw)
                topics = Counter(row.topic for row in item.topic_comparisons)
                duplicates = {topic for topic, n in topics.items() if n > 1}
                if not duplicates or set(topics) - set(sent['comparison_topics']):
                    continue
                saved_case = by_case[item.case_id]
                history = {row['ref']: row for row in saved_case['past_observations']}
                timeline = Timeline.model_validate(timelines[item.case_id])
                anchor = datetime.fromisoformat(saved_case['anchor_time'])
                past = model_past(make_past(timeline, anchor, allow_retrospective=True))
                checked, errors = bind_source_selections(
                    item, request, past, sent['comparison_topics'], current, history)
                assert all(row.relation == 'UNKNOWN' for row in checked.topic_comparisons
                           if row.topic in duplicates)
                counts['model_case_records'] += 1
                counts['duplicates_marked_unknown'] += len(duplicates)
                counts['source_bound_matches'] += sum(row.relation == 'MATCH' for row in checked.topic_comparisons)
                counts['other_source_errors'] += sum(row['topic'] not in duplicates for row in errors)
                checked = enforce_requirements(checked, plan)
                assert not set(checked.eligible_topics) & duplicates
                counts['cases_with_eligible_topics'] += bool(checked.eligible_topics)
                counts['eligible_topics_after_prerequisites'] += len(checked.eligible_topics)
    assert counts['model_case_records'] > 0
    return {'status': 'VERIFIED', 'counts': dict(counts), 'new_model_calls': False,
            'scope': 'stored applicability outputs and normal source/prerequisite validation'}


if __name__ == '__main__':
    print(json.dumps(audit(Path(REPLAY_ROOT))))
