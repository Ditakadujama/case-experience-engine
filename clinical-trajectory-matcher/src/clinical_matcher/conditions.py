"""Trace each planned comparison condition to the query's own observed facts.

The 2026-11-30 handover records that LQ012 planned four conditions (心功能不全,
射血分数降低, 心动过速, 经口插管通气) and only two unrelated concepts reached the
matcher.  The condition names in a plan rarely equal the extracted concept names
("心动过速" against "窦性心动过速", "经口插管通气" against "气管插管"), so a plain
string match silently drops them.  This module maps every condition to concepts that
exist in the query's own pre-anchor facts and records, per condition, the fact kind,
the supporting sentence and the first stage where it was lost.

Nothing here invents a state: a condition with no supporting fact is reported as
UNKNOWN with the stage it disappeared, and never as absent or normal.
"""
import re

from .extract import canonical

# Clinical synonyms that a name-only match cannot bridge.  Each entry maps a condition
# pattern to concept patterns; entries are deliberately narrow and auditable.
LEXICON = (
    (re.compile(r'心功能不全|心力衰竭|心功能减低|心功能下降|收缩功能不全|收缩功能减低|心功能减退'),
     re.compile(r'心功能不全|心力衰竭|心功能减低|心功能下降|收缩功能不全|左室收缩功能减低|收缩功能减低|射血分数降低')),
    (re.compile(r'心肌损伤|心肌梗死|肌钙蛋白升高|心肌酶升高'),
     re.compile(r'心肌损伤|心肌梗死|肌钙蛋白|心肌酶')),
    (re.compile(r'射血分数|EF|LVEF', re.I),
     re.compile(r'射血分数|EF|LVEF|左室收缩功能|收缩功能减低', re.I)),
    (re.compile(r'心动过速|心率增快|心率快|心动过速发作'),
     re.compile(r'心动过速|心率增快|心率快|心率|节律')),
    (re.compile(r'经口插管|气管插管|插管通气|机械通气|有创通气'),
     re.compile(r'插管|气管插管|机械通气|有创通气|呼吸机')),
    (re.compile(r'气道|气管切开|气切|无创通气|氧疗'),
     re.compile(r'气管切开|气切|插管|无创通气|氧疗|高流量|呼吸机|气道')),
    (re.compile(r'昏迷|意识障碍|意识状态|神志|意识水平'),
     re.compile(r'昏迷|意识障碍|意识水平|神志|呼之不应|意识模糊|嗜睡')),
)


def bigrams(text):
    text = canonical(text)
    return {text[index:index + 2] for index in range(max(len(text) - 1, 1))}


def match_reason(condition, concept):
    """Why a condition names this concept, or None when it does not."""
    topic = canonical(condition)
    name = canonical(concept)
    if not topic or not name:
        return None
    if topic == name:
        return 'concept_equal'
    if len(topic) >= 2 and (topic in name or name in topic):
        return 'containment'
    grams = bigrams(topic)
    if grams and grams <= bigrams(name):
        return 'token_subset'
    for condition_pattern, concept_pattern in LEXICON:
        if condition_pattern.search(topic) and concept_pattern.search(name):
            return 'lexicon'
    return None


def condition_concepts(condition, facts, role='current'):
    """Concepts of the query's own facts that a condition names."""
    matched = {}
    for fact in facts:
        if fact.role != role or fact.polarity == 'absent':
            continue
        reason = match_reason(condition, fact.concept)
        if reason and fact.concept not in matched:
            matched[fact.concept] = {'concept': fact.concept, 'kind': fact.kind, 'match': reason,
                                     'fact_id': fact.id, 'quote': fact.evidence.quote}
    return matched


def audit_conditions(conditions, query_facts):
    """One row per planned condition, with the stage where it could not be traced."""
    rows = []
    for condition in conditions:
        topic = condition.topic if hasattr(condition, 'topic') else str(condition)
        priority = getattr(condition, 'priority', 'support')
        required = list(getattr(condition, 'required_topics', []) or [])
        goals = list(getattr(condition, 'goals', []) or [])
        matched = condition_concepts(topic, query_facts)
        row = {'topic': topic, 'priority': priority, 'goals': goals, 'required_topics': required,
               'query_concepts': [item['concept'] for item in matched.values()],
               'fact_kinds': sorted({item['kind'] for item in matched.values()}),
               'query_quotes': [item['quote'] for item in matched.values()][:4],
               'matches': list(matched.values())[:8]}
        if matched:
            row.update(status='FOUND_IN_QUERY', first_loss_stage=None,
                       reason='条件在查询截止前原文中找到对应事实')
        else:
            row.update(status='UNKNOWN', first_loss_stage='query_fact_naming',
                       reason='条件在查询事实中没有可对应的原文状态；保持 UNKNOWN，不推断为阴性或正常')
        rows.append(row)
    return rows


def requested_concepts(conditions, query_facts):
    """Concept names to treat as comparable even when their kind is not clinical."""
    found = set()
    for condition in conditions:
        topic = condition.topic if hasattr(condition, 'topic') else str(condition)
        found.update(condition_concepts(topic, query_facts))
    return found
