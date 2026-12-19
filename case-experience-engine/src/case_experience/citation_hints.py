"""Optional primary-topic source excerpts for the first answer draft."""
import re
from difflib import SequenceMatcher


def explicit_topic(text, topic):
    """Only use affirmative clauses. Abstain on ambiguous scope or mixed grades."""
    if not topic or topic not in text:
        return False
    if re.search(r'未见|未出现|未使用|不伴|否认|排除|既往|曾有|疑似|不详|可能|待查|拟|计划|考虑|[?？]',text):
        return False
    if re.search(r'(?:无|非|不|未|没有)(?:明显|持续|出现|再|发生|处于|明确)*' + re.escape(topic),text):
        return False
    if re.search(re.escape(topic)+r'(?:已)?(?:消失|缓解|解除|待排|好转|纠正)',text):
        return False
    if re.fullmatch(r'[浅中深]度?昏迷',topic):
        return set(re.findall(r'([浅中深])度?昏迷',text)) == {topic[0]} and not re.search('神清|清醒|意识清楚',text)
    return True


def eligible_events(bundle, verified, primary):
    for unit in bundle.get('case_evidence_units', []):
        topic = unit.get('comparison_topic')
        if topic not in primary or (unit['case_id'], topic) not in verified:
            continue
        for event in unit.get('events', []):
            day = (event.get('occurred_at') or '')[:10]
            if event.get('event_id') not in unit.get('event_refs', []):
                continue
            if re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
                yield unit, event, day


def source_hints(events, originals):
    hints = []
    seen = set()
    for unit, event, day in events:
        case, topic = unit['case_id'], unit['comparison_topic']
        if case in seen:
            continue
        claim = re.sub(r'\s+', '', unit['text'])[:500]
        if not explicit_topic(claim,topic):
            continue
        grade_bound = bool(re.fullmatch(r'[浅中深]度?昏迷', topic)) and any(
            explicit_topic(ref.get('quote',''),topic) for ref in event.get('source_refs', []))
        for record in originals.get((case, day), []):
            for quote in re.split(r'(?<=[。！？；])|\n', record['text']):
                quote = quote.strip()
                if not 12 <= len(quote) <= 180 or not explicit_topic(quote,topic):
                    continue
                if re.search(r'昨日|前日|前天|既往|入院前|\d{1,2}[月/-]\d{1,2}(?:日|号)?', quote):
                    continue
                match = SequenceMatcher(None, claim, re.sub(r'\s+', '', quote), autojunk=False).find_longest_match()
                # A named grade is independently bound in all three sources.
                if not grade_bound and (match.size < 12 or topic not in claim[match.a:match.a+match.size]):
                    continue
                hints.append(dict(case_id=case, evidence_id=unit['id'], topic=topic, day=day,
                                  event_id=event['event_id'], quote=quote, field=record['field'],
                                  record_id=str(record['record_id']), version=record['sha256']))
                seen.add(case)
                break
            if case in seen:
                break
        if len(hints) == 2:
            break
    return hints
