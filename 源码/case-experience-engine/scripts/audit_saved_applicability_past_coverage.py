"""Compare saved applicability inputs with permitted Past events.

Literal mentions identify candidate omissions. They do not establish clinical
state or comparability. Clinical text and patient keys remain on the server.
"""
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import re
import sys

candidate = globals().get('CANDIDATE_STAGE')
if candidate:
    sys.path.insert(0, candidate+'/src')
    from case_experience.applicability import past_observation_book
    from case_experience.engine import model_past
    from case_experience.models import PastCase


def load(path):
    return json.loads(path.read_text())


def normalized(text):
    return re.sub(r'\s+', '', text).casefold()


reports = {}
for root_name in REPLAY_ROOTS:
    root = Path(root_name)
    totals = Counter()
    for trace in sorted((root/'traces').iterdir()):
        comparisons = trace/'04_applicability.json'
        reranked = trace/'03_reranked_cases.json'
        if not all(path.is_file() for path in (comparisons, reranked)):
            continue
        checks, cases = load(comparisons), load(reranked)
        if not isinstance(checks, list) or not isinstance(cases, list):
            continue
        books = {}
        for model in sorted(trace.glob('model_applicability_*.json')):
            record = load(model)
            if 'messages' not in record:
                continue
            payload = json.loads(record['messages'][1]['content'])
            if 'validation_feedback' in payload:
                continue
            for case in payload['cases']:
                books.setdefault(case['case_id'], case['past_observations'])
        cases = {case['case_id']:case for case in cases}
        totals['queries_with_comparison_results'] += 1
        topics = list(dict.fromkeys(row['topic'] for check in checks for row in check['topic_comparisons']))
        for check in checks:
            case_id = check['case_id']
            if case_id not in books or case_id not in cases:
                totals['compared_pairs_without_input_book'] += 1
                continue
            case = cases[case_id]
            anchor = datetime.fromisoformat(case['anchor_time'])
            book = books[case_id]
            sent_event_ids = {row['event_id'] for row in book}
            sent = [normalized(row['text']) for row in book]
            past_events = case['past_state']
            omitted = [event for event in past_events if event['event_id'] not in sent_event_ids]
            revised = []
            if candidate:
                selected = model_past(PastCase.model_validate(case), topics)['past_state']
                assert all(event['relative_hours'] <= 0 for event in selected)
                selected_ids = {event['event_id'] for event in selected}
                assert selected_ids <= {event['event_id'] for event in past_events}
                totals['old_events_displaced_by_budget'] += len(sent_event_ids - selected_ids)
                revised = [normalized(row['text']) for row in past_observation_book({'past_state':selected}).values()]
            totals['case_query_pairs'] += 1
            totals['past_events_available'] += len(past_events)
            totals['past_events_with_sent_spans'] += len(sent_event_ids)
            totals['case_query_pairs_with_omitted_events'] += bool(omitted)
            for comparison in check['topic_comparisons']:
                if comparison['relation'] != 'UNKNOWN':
                    continue
                totals['unknown_topics'] += 1
                term = normalized(comparison['topic'])
                if not term or any(term in text for text in sent):
                    continue
                hits = [event for event in omitted if term in normalized(event['text'])]
                if hits:
                    totals['unknown_topics_with_literal_mention_only_in_omitted_events'] += 1
                    latest = max(datetime.fromisoformat(event['occurred_at']) for event in hits)
                    days_before_anchor = (anchor.date() - latest.astimezone(anchor.tzinfo).date()).days
                    totals['omitted_mention_latest_same_day' if days_before_anchor == 0 else
                           'omitted_mention_latest_previous_1_to_3_days' if 1 <= days_before_anchor <= 3 else
                           'omitted_mention_latest_older'] += 1
                    if days_before_anchor == 0:
                        totals['such_unknown_topics_with_omitted_mention_on_anchor_date'] += 1
                        totals['previously_omitted_same_day_mentions_now_sent'] += any(term in text for text in revised)
    reports[root.name] = dict(totals)
print(json.dumps({'reports':reports, 'scope':'literal omitted-mention audit of saved permitted Past and actual model inputs'}))
