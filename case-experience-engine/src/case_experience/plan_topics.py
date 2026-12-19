"""Turn planner topics into single verifiable states before comparability runs.

Two defects were measured on the automatic LQ217 plans audited on 2026-11-26:

1. A target was named by joining two states ("昏迷伴气管切开有创通气").  The
   applicability model reaches MATCH for a topic only from source text that states the
   whole topic, so a joined name collapses to MISMATCH or UNKNOWN as soon as one component
   is absent, even though the remaining components are MATCH on their own.  On the same
   plans the planner already listed those components as required topics, so the joined
   name carried no condition that its own rule did not carry separately.
2. Routine inflammatory markers ("CRP升高", "PCT轻度升高") were listed as required topics
   of a diagnostic target.  The planner prompt already treats routine markers as background
   for diagnostic and trajectory goals; a past observation that omits a marker is UNKNOWN,
   not normal, so such a condition can only remove otherwise eligible cases.

Both repairs above were written without looking at the goal of the target, and that order
is wrong for treatment use (TREATMENT_PATH, RESPONSE_PATTERN): a plan that names a state
together with the condition the treatment depends on ("感染性休克伴乳酸升高") loses the
conjunction as soon as the name is split, and the copy-paste cleanup drops the conditions
that every treatment target repeats.  Either way a treatment path could be authorized from
the one component that matched while the other necessary condition was UNKNOWN or opposite.
A treatment target therefore keeps every component and every condition: the names are
split so that each state can be verified on its own, but all of them must still be MATCH
before that treatment target is eligible.  A target that also serves another goal keeps the
treatment conjunction too.

The repair is deterministic and runs for every question: a joined target becomes one
target per component, each keeping the rule's goals, the reason and every precondition
that is neither a component of the joined name nor a routine marker for a non-treatment
goal.  Absence of evidence still blocks: nothing here turns UNKNOWN into MATCH, and
treatment goals keep their laboratory and organ-support conditions.
"""
import re

from .models import Plan

SEPARATORS = ('、', '伴有', '合并有', '合并', '伴')
# A negated conjunction ("肺炎不伴休克", "无合并感染") is one state, not two.  Splitting it
# on 伴/合并 would manufacture an affirmative "休克" that the plan never asked for.
NEGATION_BEFORE = re.compile(r'[不无未非否]$')
TREATMENT_GOALS = {'TREATMENT_PATH', 'RESPONSE_PATTERN'}
ROUTINE_MARKER = re.compile(
    r'C反应蛋白|CRP|降钙素原|PCT|白细胞|中性粒细胞|淋巴细胞|血沉|炎症指标|感染指标|IL-?6', re.I)
STATE_SUFFIX = re.compile(r'(状态|情况|表现)$')
MIN_PART = 2


def stronger_priority(first, second):
    """primary wins when a repaired topic serves both a main and a background target."""
    return 'primary' if 'primary' in (first, second) else 'support'


def same_state(first, second):
    """A prerequisite that only restates a component with a suffix is the same state."""
    left = STATE_SUFFIX.sub('', first.strip())
    right = STATE_SUFFIX.sub('', second.strip())
    return bool(left) and left == right


def split_on(text, separator):
    """Split at a separator unless it is negated ("不伴", "无合并")."""
    if separator not in text:
        return [text]
    pieces = []
    start = 0
    for match in re.finditer(re.escape(separator), text):
        if NEGATION_BEFORE.search(text[max(0, match.start() - 1):match.start()]):
            continue
        pieces.append(text[start:match.start()])
        start = match.end()
    pieces.append(text[start:])
    return [piece.strip() for piece in pieces]


def split_topic(name):
    """Split a joined topic into its state names; leave a single state untouched."""
    parts = [name]
    for separator in SEPARATORS:
        expanded = []
        for part in parts:
            pieces = split_on(part, separator)
            if len(pieces) > 1 and all(len(piece) >= MIN_PART for piece in pieces):
                expanded.extend(pieces)
            else:
                expanded.append(part)
        parts = expanded
    return list(dict.fromkeys(parts))


def repair_plan(plan):
    """Return (repaired plan, repair log).  A plan without the two defects is unchanged."""
    if not plan.need_case_experience or not plan.comparison_requirements:
        return plan, []
    rules = {rule.topic: rule for rule in plan.comparison_requirements}
    repairs = []
    focus = []
    repaired = {}
    targets = list(dict.fromkeys(plan.focus))

    def restates(topic, other):
        return topic == other or same_state(topic, other)

    def is_treatment(rule):
        return bool(set(rule.goals) & TREATMENT_GOALS)

    # A plan whose targets all repeat the same condition set — each target and every other
    # target — collapses all eligibility into one conjunction: one missing state disables
    # every experience.  That is the audited copy-paste pattern for diagnostic targets.
    # For a treatment target the repeated states are what the treatment decision depends on,
    # so a group that would lose a treatment condition is left whole and the skip is logged.
    signatures = {target: tuple(sorted(rules[target].required_topics))
                  for target in targets if target in rules}
    if len(signatures) == len(targets) and len(set(signatures.values())) == 1:
        cross = {target: [topic for topic in rules[target].required_topics
                          if any(restates(topic, other) for other in targets if other != target)]
                 for target in signatures}
        treatment = [target for target in signatures if cross[target] and is_treatment(rules[target])]
        if treatment:
            repairs.append({'topic': treatment[0],
                            'action': 'skip_cross_target_conditions_for_treatment',
                            'topics': list(targets)})
        else:
            for target in signatures:
                rule = rules[target]
                if not cross[target]:
                    continue
                keep = [topic for topic in rule.required_topics if topic not in cross[target]] or [target]
                rules[target] = rule.model_copy(update={'required_topics': keep})
                repairs.append({'topic': target, 'action': 'drop_cross_target_conditions',
                                'dropped': cross[target]})

    for target in targets:
        rule = rules.get(target)
        if rule is None:
            focus.append(target)
            continue
        components = split_topic(target)
        expanded = [part for topic in rule.required_topics for part in split_topic(topic)]
        others = []
        for part in dict.fromkeys(expanded):
            restated = [component for component in components if same_state(part, component)]
            if part in components:
                continue
            if restated:
                repairs.append({'topic': target, 'action': 'fold_restated_condition',
                                'condition': part, 'component': restated[0]})
                continue
            others.append(part)
        treatment = is_treatment(rule)
        # A treatment target keeps the whole conjunction: all components and every other
        # condition must be MATCH, so one matching state cannot authorize it alone.
        conjunction = list(dict.fromkeys([*components, *others]))
        if treatment and (len(conjunction) > 12 or len({*focus, *components}) > 12):
            entry = repaired.get(target)
            if entry is None:
                focus.append(target)
                repaired[target] = {'topic': target, 'goals': list(rule.goals),
                                    'required_topics': list(rule.required_topics),
                                    'reason': rule.reason[:500], 'priority': rule.priority}
            else:
                entry['goals'] = list(dict.fromkeys([*entry['goals'], *rule.goals]))
                entry['required_topics'] = list(dict.fromkeys([*entry['required_topics'], *rule.required_topics]))
                entry['priority'] = stronger_priority(entry['priority'], rule.priority)
            repairs.append({'topic': target, 'action': 'keep_compound_treatment_target',
                            'reason': 'condition set would exceed the plan limit'})
            continue
        if len(components) > 1:
            repairs.append({'topic': target, 'action': 'split_target', 'components': components})
        for component in components:
            if treatment:
                required = list(conjunction)
            else:
                required = [component] + [part for part in others if part != component]
            dropped = []
            if not treatment:
                kept = []
                for part in required:
                    if part != component and ROUTINE_MARKER.search(part):
                        dropped.append(part)
                    else:
                        kept.append(part)
                required = kept
                if dropped:
                    repairs.append({'topic': component, 'action': 'drop_routine_marker', 'dropped': dropped})
            entry = repaired.get(component)
            if entry is None:
                focus.append(component)
                repaired[component] = {'topic': component, 'goals': list(rule.goals),
                                       'required_topics': list(dict.fromkeys(required)),
                                       'reason': rule.reason[:500], 'priority': rule.priority}
            else:
                entry['goals'] = list(dict.fromkeys([*entry['goals'], *rule.goals]))
                entry['required_topics'] = list(dict.fromkeys([*entry['required_topics'], *required]))
                entry['priority'] = stronger_priority(entry['priority'], rule.priority)
    if not repairs:
        return plan, []
    data = plan.model_dump(mode='json')
    data['focus'] = focus
    data['comparison_requirements'] = list(repaired.values())
    return Plan.model_validate(data), repairs
