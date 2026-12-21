import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from difflib import SequenceMatcher
import json
import hashlib
import re
import httpx
from pydantic import ValidationError
from time import monotonic
from unicodedata import normalize
from uuid import uuid4
from .citation_hints import eligible_events, source_hints
from .models import (Plan, SliceBatch, DecisionPoints, EpisodeBatch, DecisionEpisodeRecord, GroundedApplicability,
                     Bundle, Guard, OriginalFactCheck, AnswerDraft, BuildResponse, BuildRequest, PlanResponse,
                     LiteralSentence, LAB_MEASUREMENT)
from .temporal import split, snapshot_hash, event_payload, decision_windows, can_use_hourly_event, comparison_time, BoundaryError
from .audit import Trace
from .adapters import ServiceError
from .event_selection import select_events, is_critical, fit_future_inputs
from .matcher_retriever import query_documents
from .plan_topics import repair_plan
from .applicability import (comparison_topics, current_observation_book, past_observation_book,
                            SourceApplicabilityBatch, bind_source_selections, enforce_requirements,
                            validate_comparison)

SLICE_GOALS={'diagnostic_clues':'DIAGNOSTIC_CLUE','future_trajectory':'TRAJECTORY','risk_signals':'RISK_SIGNAL',
             'treatment_path':'TREATMENT_PATH','response_pattern':'RESPONSE_PATTERN','outcome_reference':'OUTCOME_REFERENCE'}
BUNDLE_GOALS={'diagnostic_patterns':'DIAGNOSTIC_CLUE','trajectory_branches':'TRAJECTORY','risk_patterns':'RISK_SIGNAL',
              'treatment_paths':'TREATMENT_PATH','response_patterns':'RESPONSE_PATTERN','outcome_patterns':'OUTCOME_REFERENCE'}
STAGES=['01_case_plan','02_top20_cases','03_reranked_cases','04_applicability','05_case_evidence',
        '06_decision_points','07_decision_episodes','08_case_experience_bundle','09_fixed_knowledge',
        '10_final_input','11_draft_answer','12_guard','13_final_answer']


class RecallTimeout(TimeoutError):
    """The recall budget expired independently of the build."""



def dump(value):
    return value.model_dump(mode='json')


def mentions_id(answer, identifier):
    return re.search(r'(?<![A-Za-z0-9_/-])' + re.escape(identifier)
                     + r'(?![A-Za-z0-9_-]|/[^\s])', answer) is not None


NUMBER = re.compile(r'(?<![\d.])[−-]?\d+(?:\.\d+)?(?!\d|\.\d)')


def unsupported_cited_measurements(draft, units, unit_dates, originals):
    # Literal presence is a necessary check for directly reported values. The
    # semantic review still checks that the value belongs to the right metric and day.
    numbers_by_day = {
        key: {Decimal(match.group().replace('−', '-')) for record in records
              for match in NUMBER.finditer(normalize('NFKC', record['text']))}
        for key, records in originals.items()
    }
    unsupported = set()
    for fragment in re.finditer(r'[^。；！？\n]+', draft):
        claim = fragment.group().strip()
        measures = LAB_MEASUREMENT.findall(normalize('NFKC', claim))
        if not measures:
            continue
        cited = [unit for unit in units if mentions_id(claim, unit['id'])]
        if not cited:
            continue
        visible = {number for unit in cited for day in unit_dates[unit['id']]
                   for number in numbers_by_day.get((unit['case_id'], day), ())}
        for measure in measures:
            # Percentages may be derived proportions. Leave them to semantic review.
            if measure.endswith('%'):
                continue
            number = NUMBER.search(measure)
            if number and Decimal(number.group().replace('−', '-')) not in visible:
                unsupported.add(claim)
                break
    return unsupported


def uncited_case_ids(answer, bundle):
    units_by_case = {}
    for unit in bundle['case_evidence_units']:
        units_by_case.setdefault(unit['case_id'], []).append(unit['id'])
    return sorted(case_id for case_id, unit_ids in units_by_case.items()
                  if mentions_id(answer,case_id) and not any(mentions_id(answer,unit_id) for unit_id in unit_ids))


def literal_original_observation(bundle):
    for unit in bundle['case_evidence_units']:
        text = unit['text'].strip()
        if not text or len(text) > 220:
            continue
        for event in unit.get('events', []):
            day = event.get('occurred_at', '')[:10]
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
                continue
            if any(
                ref.get('verification_status') == 'original_record'
                and ref.get('quote', '').strip() == text
                for ref in event.get('source_refs', [])
            ):
                return (f"历史病例 {unit['case_id']} 在 {day} 的病历原文"
                        f"（{unit['id']}）：「{text}」\n上述仅为历史病例观察。")
    return None


def priority_scope(case, check, plan):
    """Classify how a comparable case supports this question.

    ``excluded`` means a necessary condition of a primary target conflicts, so the case
    may not be used for that purpose.  ``primary_verified`` means every primary target
    passed its required conditions.  Anything else is background-only similarity.
    """
    rules = {rule.topic: rule for rule in plan.comparison_requirements}
    primary = [topic for topic in plan.focus if rules.get(topic) and rules[topic].priority == 'primary']
    if not primary or check is None:
        return 'unclassified', {'primary_topics': primary, 'reason': '计划未标主要项'}
    relations = {row.topic: row.relation for row in check.topic_comparisons}
    needed = list(dict.fromkeys([*primary, *(topic for name in primary
                                              for topic in rules[name].required_topics)]))
    conflicts = [topic for topic in needed if relations.get(topic) == 'MISMATCH']
    if conflicts:
        return 'excluded', {'primary_topics': primary, 'conflicting_conditions': conflicts,
                            'reason': '主要项的必要条件相反，不能用于该用途'}
    verified = set(check.eligible_topics)
    missing = [topic for topic in primary if topic not in verified]
    if not missing:
        return 'primary_verified', {'primary_topics': primary, 'reason': '主要项及必要条件均已核实'}
    return 'partial_similarity', {'primary_topics': primary, 'unverified_primary': missing,
                                  'reason': '主要项未全部核实，只有背景相似'}


def candidate_display_rows(rows, checks, audit):
    """Page-facing candidate rows in the verified display order.

    ``rows`` keep the matcher/bridge order the interface returned; each row is annotated
    with that original rank (``matcher_rank``), the display position after comparability
    ordering, the support tier and its reason.  ``matcher_rank`` is read from the row the
    bridge produced, never from this list's index: a candidate dropped at the bridge leaves
    a gap (1, 3), and renumbering the survivors would report the wrong interface position.
    A local or history path without a matcher rank keeps ``None`` rather than pretending
    its list index is an interface rank.  A case excluded for a conflicting necessary
    condition keeps its row without a position, so the page can show why it is not used
    instead of dropping it silently.
    """
    checks_by_case = {check.case_id: check for check in checks}
    audit_by_case = {row['case_id']: row for row in audit}
    output = []
    for row in rows:
        audit_row = audit_by_case.get(row['case_id'], {})
        check = checks_by_case.get(row['case_id'])
        entry = {**row, 'matcher_rank': row.get('matcher_rank'),
                 'display_position': audit_row.get('display_position'),
                 'experience_scope': audit_row.get('scope', ''),
                 'scope_reason': audit_row.get('reason', ''),
                 'comparable': bool(check and check.usable and not check.fatal_mismatch
                                    and audit_row.get('scope') != 'excluded')}
        if not audit_row and check is not None:
            # Comparability removed it before ordering; it is not a conflicting case.
            entry['experience_scope'] = 'not_comparable'
            entry['scope_reason'] = check.fatal_mismatch_reason or '未通过可比性核验，不能作为经验依据'
        if check:
            if entry['display_position'] and entry['display_position'] <= 5:
                primary = set(audit_row.get('primary_topics', []))
                entry['comparison_evidence'] = [
                    {'topic': item.topic, 'primary': item.topic in primary,
                     'relation': item.relation, 'reason': item.reason,
                     'current_quote': item.current_observation,
                     'historical_quote': item.past_observation,
                     'event_ref': item.past_event_ref}
                    for item in check.topic_comparisons
                    if item.topic in primary or item.topic in check.eligible_topics
                ]
            entry['comparable_topics'] = check.eligible_topics
            entry['important_differences'] = check.important_differences
            entry['rejection_reason'] = check.fatal_mismatch_reason
        output.append(entry)
    output.sort(key=lambda entry: (entry['display_position'] is None,
                                   entry['display_position'] or 10 ** 6,
                                   entry['matcher_rank'] if entry['matcher_rank'] is not None else 10 ** 6))
    return output


def order_by_priority(cases, checks, plan):
    """Stable order by support tier; a conflicting necessary condition removes the case."""
    by_id = {check.case_id: check for check in checks}
    tiers = {'primary_verified': 0, 'partial_similarity': 1, 'unclassified': 0, 'excluded': 9}
    ordered = []
    audit = []
    for index, case in enumerate(cases):
        scope, detail = priority_scope(case, by_id.get(case.case_id), plan)
        audit.append({'case_id': case.case_id, 'original_position': index + 1,
                      'scope': scope, **detail})
        if scope == 'excluded':
            continue
        case.experience_scope = scope if scope != 'unclassified' else ''
        ordered.append((tiers[scope], index, case))
    ordered.sort(key=lambda row: (row[0], row[1]))
    result = [case for _, _, case in ordered]
    for position, case in enumerate(result, 1):
        audit_by_case = next(row for row in audit if row['case_id'] == case.case_id)
        audit_by_case['display_position'] = position
    return result, audit


def accept_episode_topic(episode, comparable_topics, verified_treatment_topics):
    """Return (episode, note) for a treatment episode's comparison topic.

    A comparable row is kept only on a topic that passed comparability as a treatment item
    for this case.  Three model mistakes keep the case/point pair as a recorded, unusable
    row instead of discarding the batch: a topic outside the case's comparable topics, a
    topic that passed comparability for another goal, or a case with no verified treatment
    item.  Source, action and timing checks remain fatal elsewhere and are not relaxed here.
    """
    if not episode.comparable:
        return episode, ''
    if episode.comparison_topic not in comparable_topics:
        return episode.model_copy(update={'comparable': False}), 'topic_outside_comparable_topics'
    if episode.comparison_topic not in verified_treatment_topics:
        note = ('no_verified_treatment_topic' if not verified_treatment_topics
                else 'topic_not_verified_for_treatment')
        return episode.model_copy(update={'comparable': False}), note
    return episode, ''


def compact_episode_case(payload):
    """Avoid repeating identical event text in its source reference."""
    case = dict(payload)
    for field in ('past_state', 'future_events'):
        events=[]
        for event in payload[field]:
            references=[]
            for ref in event['source_refs']:
                model_ref = {'source_id': ref['source_id']}
                if ref.get('quote') == event.get('text'):
                    model_ref['quote_is_event_text'] = True
                else:
                    model_ref['quote'] = ref['quote']
                references.append(model_ref)
            events.append({**event,'source_refs':references})
        case[field]=events
    return case


def batches(items, size=4):
    return [items[i:i+size] for i in range(0,len(items),size)]


def bounded_events(events,anchor,past=False,focus=()):
    """Keep traceable source excerpts for a stage, not entire repeated documents.

    Selection uses only already permitted events. Past is chosen without future;
    omitted records remain in the trace and are never interpreted as normality.
    """
    if not past:
        return select_events(events,anchor)['events']
    latest=[event for event in reversed(events) if comparison_time(event)<=anchor]
    observations=[event for event in latest if event.kind=='observation'][:2]
    treatments=[event for event in latest if event.kind=='treatment'][:2]
    terms={''.join(topic.split()).casefold() for topic in focus if topic.strip()}
    related=[]
    if terms:
        for event in latest:
            if (event.kind not in {'observation','treatment'} or
                    event.occurred_at.astimezone(anchor.tzinfo).date()!=anchor.date()):
                continue
            text=''.join(event.text.split()).casefold()
            if any(term in text for term in terms):
                related.append(event)
    selected=observations+treatments
    if related:
        selected=observations[:1]+treatments[:1]+related+observations[1:]+treatments[1:]
    first=next((event for event in reversed(latest) if event.kind=='observation'),None)
    if first is not None:selected.append(first)
    # Preserve whole source events within the input budget.
    # A source omitted for budget is unknown, never a negative finding.
    bounded=[];size=0;seen=set()
    for event in selected:
        if event.event_id in seen:continue
        cost=len(event.text)+sum(len(r.quote) for r in event.source_refs)
        if size+cost>20000:continue
        bounded.append(event);seen.add(event.event_id);size+=cost
    bounded.sort(key=lambda e:(comparison_time(e),e.event_id))
    return [{**event_payload(e,anchor),'excerpt_truncated':False} for e in bounded]


def model_past(case,topics=()):
    return {'case_id':case.case_id,'anchor_time':case.anchor_time.isoformat(),
        'past_state':bounded_events(case.past_state,case.anchor_time,past=True,focus=topics),
        'missing_information':'只提供近期有限来源片段，遗漏不代表阴性或正常。'}


def followup_events(events, anchor, goals, time_horizons):
    """Filter permitted follow-up without serializing entire source events."""
    horizon=max(time_horizons) if time_horizons else None
    include_treatment=bool(goals & {'TREATMENT_PATH','RESPONSE_PATTERN'})
    return [e for e in events
            if (e.kind!='outcome' or 'OUTCOME_REFERENCE' in goals)
            and (e.kind!='treatment' or include_treatment)
            and (horizon is None or (comparison_time(e)-anchor).total_seconds()/3600<=horizon)]


def current_input(req):
    # Check before planning and final generation too, including case-disabled
    # requests. Retrieval validation alone leaves the final reasoner exposed.
    documents=query_documents(req)
    data={'USER_REQUEST':req.doctor_question,'CURRENT_PATIENT':dump(req.current_patient_key_context),
            'CURRENT_DOCUMENT_PROVENANCE':[{key:value for key,value in document.items() if key!='text'}
                                           for document in documents],
            'QUERY_ANCHOR_TIME':req.query_anchor_time.isoformat(),'ANALYSIS_SCOPE':req.analysis_scope}
    if req.analysis_scope=='retrospective_summary':
        from .summary_source import LIMITATIONS
        data.update(ANALYSIS_SCOPE=req.analysis_scope,SOURCE_LIMITATIONS=LIMITATIONS)
    return data


def exact_ids(outputs, cases):
    ids=[x.case_id for x in outputs]
    if len(ids)!=len(set(ids)) or set(ids)!={c.case_id for c in cases}:
        raise BoundaryError('模型病例集合与输入不一致')


async def recheck_applicability_references(models, trace, payload, req, topics,
                                            current_book, past_payloads, past_books, checked, rejections):
    """Recheck only rejected references, keeping all previously bound comparisons."""
    correction_topics={value.case_id:[error['topic'] for error in value.source_validation_errors]
                       for value in checked if value.source_validation_errors}
    affected=[value for value in checked if value.case_id in correction_topics]
    repair_payload={**payload,'cases':[case for case in payload['cases']
                    if case['case_id'] in correction_topics],
        'comparison_topics':list(dict.fromkeys(topic for values in correction_topics.values() for topic in values)),
        'correction_topics_by_case':correction_topics,'validation_feedback':rejections,
        'correction_instruction':'仅返回每病例correction_topics_by_case中的项目；重新选择有效原文编号，无依据则UNKNOWN。'}
    try:
        corrected=await models.call('applicability',repair_payload,SourceApplicabilityBatch,trace)
        exact_ids(corrected.cases,affected)
        originals={value.case_id:value for value in checked}
        replacements={}
        for item in corrected.cases:
            case_id=item.case_id;required=correction_topics[case_id]
            if {row.topic for row in item.topic_comparisons}!=set(required):
                raise BoundaryError('纠错结果未覆盖指定项目')
            correction,errors=bind_source_selections(item,req,past_payloads[case_id],required,current_book,past_books[case_id])
            originals_by_topic={row.topic:row for row in originals[case_id].topic_comparisons}
            originals_by_topic.update({row.topic:row for row in correction.topic_comparisons})
            replacement=validate_comparison(GroundedApplicability(case_id=case_id,
                topic_comparisons=list(originals_by_topic.values())),req,past_payloads[case_id],topics)
            replacement.source_validation_errors=errors
            replacements[case_id]=replacement
        checked=[replacements.get(value.case_id,value) for value in checked]
        repair={'status':'RECHECKED','initial_reference_errors':len(rejections),
                'remaining_reference_errors':sum(len(value.source_validation_errors) for value in checked)}
    except Exception as exc:
        repair={'status':'REJECTED','error_type':type(exc).__name__,
                'initial_reference_errors':len(rejections),'remaining_reference_errors':len(rejections)}
    return checked, repair


class EvidenceReferenceError(BoundaryError):
    def __init__(self, message, field, invalid, allowed):
        super().__init__(message)
        self.details={'reference_type':field,'invalid_refs':sorted(invalid),
                      'allowed_refs':sorted(allowed)}


class EvidenceGoalError(BoundaryError):
    def __init__(self, message, field, topic, allowed):
        super().__init__(message)
        self.details={'field':field,'goal':SLICE_GOALS[field],
                      'invalid_topic':topic,'allowed_topics':list(allowed)}


def validate_slice(item, case_payload, goals):
    events={e['event_id']:e for e in case_payload['past_state']+case_payload['future_events']}
    future={e['event_id'] for e in case_payload['future_events']}
    sources={r['source_id'] for e in events.values() for r in e['source_refs']}
    treatments={e['treatment_ref'] for e in events.values() if e['treatment_ref']}
    for field,allowed in (('event_refs',events.keys()),('source_refs',sources),('treatment_refs',treatments)):
        invalid=set(getattr(item,field))-set(allowed)
        if invalid:
            raise EvidenceReferenceError('病例证据引用不存在或跨病例',field,invalid,allowed)
    count=0
    for field,goal in SLICE_GOALS.items():
        claims=getattr(item,field)
        if goal not in goals and claims:
            raise EvidenceGoalError('未启用目标不能生成经验',field,None,[])
        for claim in claims:
            if 'comparable_topics' in case_payload and claim.comparison_topic not in case_payload['comparable_topics']:
                raise EvidenceGoalError('经验项目未通过该历史病例的可比性核验',field,
                    claim.comparison_topic,case_payload['comparable_topics'])
            if 'topics_by_goal' in case_payload and claim.comparison_topic not in case_payload['topics_by_goal'].get(goal, []):
                raise EvidenceGoalError('经验项目未获准用于该经验类型',field,
                    claim.comparison_topic,case_payload['topics_by_goal'].get(goal, []))
            if not set(claim.event_refs)<=events.keys():
                raise EvidenceReferenceError('经验引用不存在','event_refs',
                    set(claim.event_refs)-events.keys(),events.keys())
            bound_sources={r['source_id'] for ref in claim.event_refs for r in events[ref]['source_refs']}
            bound_treatments={events[ref]['treatment_ref'] for ref in claim.event_refs if events[ref]['treatment_ref']}
            for field,allowed in (('source_refs',bound_sources),('treatment_refs',bound_treatments)):
                invalid=set(getattr(claim,field))-allowed
                if invalid:
                    raise EvidenceReferenceError('来源、治疗与事件未绑定',field,invalid,allowed)
            # Every cited event must have a cited source, not just one event in a long list.
            if any(not set(claim.source_refs)&{r['source_id'] for r in events[ref]['source_refs']} for ref in claim.event_refs):
                raise BoundaryError('事件没有对应来源')
            if not set(claim.event_refs)<=set(item.event_refs) or not set(claim.source_refs)<=set(item.source_refs) or not set(claim.treatment_refs)<=set(item.treatment_refs):
                raise BoundaryError('顶层证据引用遗漏')
            if not set(claim.event_refs)&future:
                raise BoundaryError('经验缺少 Anchor 后真实事件，只有 Past 不能冒充后续经验')
            count+=1
    if not count:
        raise BoundaryError('没有问题相关的可追溯经验')


def units_from(slices, payloads):
    units=[]
    for item in slices:
        payload=payloads[item.case_id]
        events={x['event_id']:x for x in payload['past_state']+payload['future_events']}
        for field in SLICE_GOALS:
            for i,claim in enumerate(getattr(item,field)):
                unit={'id':f'{item.case_id}/{field}/{i}', 'case_id':item.case_id,
                              'anchor_time':payload['anchor_time'],'category':field,**dump(claim),
                              'events':[{k:v for k,v in events[ref].items() if k!='text'}
                                  for ref in claim.event_refs]}
                if any(source.get('verification_status')=='summary_only'
                       for event in unit['events'] for source in event['source_refs']):
                    unit['source_support']={'summary_sources_present':True,
                        'original_fact_support':'UNVERIFIED','historical_availability':'UNKNOWN'}
                units.append(unit)
    return units


def select_cases_within_budget(cases, units, budget):
    """Pick cases whose evidence units fit the output budget, preferring at least three.

    A single greedy pass in source order can spend the whole budget on the first two
    cases and drop every later one, turning a three-case build into NO_USABLE_CASE.
    Retry smallest-first when it can preserve more cases, including small samples.
    """
    cost={case.case_id:len(json.dumps([u for u in units if u['case_id']==case.case_id],
                                      ensure_ascii=False,separators=(',',':'))) for case in cases}
    def fit(order):
        chosen=[];size=0
        for case in order:
            if size+cost[case.case_id]<=budget:
                chosen.append(case);size+=cost[case.case_id]
        return chosen,size
    selected,size=fit(cases);policy='source_order'
    if len(selected)<min(3,len(cases)):
        more,smaller=fit(sorted(cases,key=lambda case:(cost[case.case_id],case.case_id)))
        if len(more)>len(selected):
            selected,size,policy=more,smaller,'smallest_first'
    return selected,size,policy,cost


class AggregationReferenceError(BoundaryError):
    def __init__(self, field, invalid, allowed):
        super().__init__('聚合模式不能跨经验类型引用')
        self.details={'field':field,'invalid_evidence_refs':invalid,'allowed_evidence_refs':allowed}


def aggregation_reference_contract(units, goals):
    return {field:[unit['id'] for unit in units
                   if SLICE_GOALS.get(unit.get('category'))==goal]
            for field,goal in BUNDLE_GOALS.items() if goal in goals}


def aggregation_coverage_contract(units, goals):
    allowed={ref for refs in aggregation_reference_contract(units,goals).values() for ref in refs}
    return {'minimum_distinct_cited_patients':1,
            'eligible_evidence_by_case':{case_id:[unit['id'] for unit in units
                if unit['case_id']==case_id and unit['id'] in allowed]
                for case_id in sorted({unit['case_id'] for unit in units})},
            'insufficient_supported_increment':'case_useful=false; do not invent patterns to reach the minimum'}


class AggregationCoverageError(BoundaryError):
    def __init__(self, used, units, goals):
        super().__init__('经验包必须实际引用至少一位历史患者')
        self.details={**aggregation_coverage_contract(units,goals),
                      'actual_distinct_cited_patients':len(used),
                      'cited_case_ids':sorted(used),
                      'uncited_case_ids':sorted({unit['case_id'] for unit in units}-used)}


class AggregationTopicError(BoundaryError):
    """A pattern must cite only units verified for its own comparison topic.

    The feedback carries the topic of every cited unit so the single retry can regroup
    instead of repeating the same mixture.
    """
    def __init__(self, field, pattern, units):
        super().__init__('聚合模式混用或遗漏可比项目，不能把一个项目的证据用于另一个项目')
        topics={unit['id']:unit.get('comparison_topic','') for unit in units}
        self.details={'field':field,'comparison_topic':pattern.comparison_topic,
                      'cited_evidence_topics':{ref:topics.get(ref,'') for ref in pattern.evidence_refs},
                      'all_evidence_topics':topics}


def validate_bundle(bundle, units, cases, goals, pre_anchor_ref_map=None):
    mapping={u['id']:u for u in units}; ids={c.case_id for c in cases}
    pre={f'{c.case_id}/{e.event_id}':c.case_id for c in cases for e in c.past_state}
    used=set()
    for field,goal in BUNDLE_GOALS.items():
        if goal not in goals and getattr(bundle,field):
            raise BoundaryError('聚合包含未启用经验目标')
        for pattern in getattr(bundle,field):
            if not set(pattern.case_ids)<=ids or not set(pattern.evidence_refs)<=mapping.keys():
                raise BoundaryError('聚合模式引用不存在')
            bound={mapping[k]['case_id'] for k in pattern.evidence_refs}
            if set(pattern.case_ids)!=bound:
                raise BoundaryError('聚合病例与证据未绑定')
            topics={mapping[k].get('comparison_topic','') for k in pattern.evidence_refs}
            verified={topic for topic in topics if topic}
            if verified and verified!={pattern.comparison_topic}:
                raise AggregationTopicError(field,pattern,units)
            invalid=[key for key in pattern.evidence_refs if mapping[key].get('category') in SLICE_GOALS
                     and SLICE_GOALS[mapping[key]['category']]!=goal]
            if invalid:
                raise AggregationReferenceError(field,invalid,
                    aggregation_reference_contract(units,goals).get(field,[]))
            used.update(bound)
    for pattern in bundle.contrastive_patterns:
        a=set(pattern.branch_a_case_ids); b=set(pattern.branch_b_case_ids)
        if a&b or not (a|b)<=ids or not set(pattern.pre_anchor_event_refs)<=pre.keys():
            raise BoundaryError('对照分支或 Anchor 前引用无效')
        if {pre[k] for k in pattern.pre_anchor_event_refs} != a|b:
            raise BoundaryError('对比分支缺少对应 Anchor 前证据')
        if pre_anchor_ref_map is not None and any(
            ref not in pre_anchor_ref_map or pattern.comparison_topic not in pre_anchor_ref_map[ref]['comparable_topics']
            for ref in pattern.pre_anchor_event_refs):
            raise BoundaryError('对比分支引用未提供或属于其他可比项目的 Anchor 前状态')
        if not set(pattern.branch_evidence_refs)<=mapping.keys() or {mapping[k]['case_id'] for k in pattern.branch_evidence_refs}!=a|b:
            raise BoundaryError('对比分支后续证据无效')
        topics={mapping[k].get('comparison_topic','') for k in pattern.branch_evidence_refs}
        if any(topics) and topics!={pattern.comparison_topic}:
            raise BoundaryError('对比分支必须属于同一已核验的可比项目')
        used.update(a|b)
    if bundle.case_useful:
        if not used:
            raise AggregationCoverageError(used,units,goals)
        if len({c.patient_id for c in cases if c.case_id in used})<=2:
            bundle.limitations.append('实际引用仅一至两位历史患者，只能作为个案观察，不支持普遍规律、疗效或概率。')
    if bundle.case_evidence_units:
        raise BoundaryError('证据单元由程序绑定，不接受模型生成来源')
    bundle.case_evidence_units=units


def prune_unbound_contrastive_patterns(bundle, pre_anchor_ref_map):
    kept = [
        pattern for pattern in bundle.contrastive_patterns
        if all(ref in pre_anchor_ref_map
               and pattern.comparison_topic in pre_anchor_ref_map[ref]['comparable_topics']
               for ref in pattern.pre_anchor_event_refs)
    ]
    removed = len(bundle.contrastive_patterns) - len(kept)
    bundle.contrastive_patterns = kept
    return removed


class Engine:
    def __init__(self, settings, index, timeline_client, models, retriever=None):
        self.s=settings;self.index=index;self.raw=timeline_client;self.models=models
        self.retriever=retriever
        self.fixed_retriever=None
        self.prepared={}

    async def resolve_fixed_knowledge(self,req,trace):
        if hasattr(trace,'fixed_knowledge_result'):
            result=trace.fixed_knowledge_result
        elif req.fixed_knowledge:
            result={'status':'CALLER_SUPPLIED','knowledge':req.fixed_knowledge,'sources':[],
                    'five_layer_trace_complete':False,'limitations':['调用方提供固定知识；未由本服务核验完整来源版本。']}
        elif self.fixed_retriever and req.retrieve_fixed_knowledge:
            async with trace.stage('fixed_knowledge_retrieval'):
                # The request contract has a 24000 character budget. Keep complete
                # evidence units and reserve space for JSON formatting.
                result=await self.fixed_retriever.retrieve(req.doctor_question,trace,
                    max_chars=max(0,23000-len(req.model_dump_json())))
        else:
            result={'status':'NOT_CONFIGURED' if req.retrieve_fixed_knowledge else 'DISABLED','knowledge':[],'sources':[],
                    'five_layer_trace_complete':False,'limitations':['本次没有固定知识检索证据。']}
        trace.fixed_knowledge_result=result
        trace.save('fixed_knowledge_status',result)
        trace.save('09_fixed_knowledge',result['knowledge'])
        return type(req).model_validate({**req.model_dump(),'fixed_knowledge':result['knowledge']})

    @property
    def retrospective(self):
        return self.s.mode=='live' and self.s.source_kind=='icu_summary'

    def source_request(self,req):
        if req.analysis_scope=='strict_historical':
            return req
        scope='retrospective_summary' if self.retrospective else 'historical_document_time'
        return req.model_copy(update={'analysis_scope':scope})

    def validate_source_scope(self, req):
        if req.analysis_scope=='strict_historical' and self.retrospective:
            raise BoundaryError('累计摘要不能用于严格历史预测；请使用有可获知时间证据的原始资料索引')

    @staticmethod
    def plan_identity(req):
        value={'request_id':req.request_id,'patient_id':req.query_patient_id,
               'excluded_patient_ids':req.excluded_patient_ids,**current_input(req)}
        return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

    def expire_plans(self):
        for token,entry in list(self.prepared.items()):
            if entry['expires']<=monotonic():
                self.prepared.pop(token)
                entry['trace'].finish(BuildResponse(request_id=entry['request_id'],trace_id=entry['trace'].trace_id,
                    status='TIMEOUT',reason='预规划等待固定知识超时',mode=self.s.mode))

    @staticmethod
    def assign_priorities(plan,question):
        """Give a legacy plan without priorities one deterministic primary target.

        The planner is asked for a priority on every rule; an older or non-compliant plan
        leaves them all at the 'support' default.  Rather than silently disabling the
        ordering, the target with the strongest literal overlap with the question becomes
        primary and the choice is recorded.  No overlap at all leaves the plan unchanged.
        """
        if not plan.comparison_requirements:
            return plan,[]
        if any(rule.priority=='primary' for rule in plan.comparison_requirements):
            return plan,[]
        def grams(text):return {text[index:index+2] for index in range(max(len(text)-1,1))}
        target=grams(question)
        scores={topic:len(grams(topic)&target)/max(len(grams(topic)),1) for topic in plan.focus}
        if not scores:
            return plan,[]
        best=max(plan.focus,key=lambda topic:(scores[topic],-plan.focus.index(topic)))
        if scores[best]<=0:
            return plan,[{'action':'priority_default_support','topic':None,
                          'reason':'计划未标主要项，且问题与各目标无字面重合，全部保留为背景项'}]
        data=plan.model_dump(mode='json')
        for rule in data['comparison_requirements']:
            if rule['topic']==best:
                rule['priority']='primary'
        return Plan.model_validate(data),[{'action':'priority_fallback_primary','topic':best,
            'overlap':round(scores[best],3),
            'reason':'计划未标主要项，按与医生问题的字面重合确定，未改变任何条件'}]

    def finalize_plan(self,plan,req,trace):
        plan=self.repair_plan_topics(plan,trace)
        plan,priority=self.assign_priorities(plan,req.doctor_question)
        if priority:
            trace.save('01b_plan_priorities',priority)
        return plan

    async def plan(self, req, trace):
        payload=current_input(req)
        try:
            return self.finalize_plan(await self.models.call('planner',payload,Plan,trace),req,trace)
        except ValidationError as exc:
            feedback=[{'location':list(error['loc']),'type':error['type'],'message':error['msg']}
                      for error in exc.errors(include_input=False,include_context=False)]
            trace.save('planner_validation_feedback',feedback)
            return self.finalize_plan(await self.models.call('planner',{
                **payload,'validation_feedback':feedback,
                'correction_instruction':'只重试一次。focus及所有required_topics的去重并集最多24项。缩小本轮经验目标范围，复用同名条件，保留每个保留目标所需的安全条件。不得删除关键禁忌或把未知改成已知。focus与required_topics都必须写成当前患者可观察的状态，不能写病因鉴别、病程演变、风险信号等目的或未来结果名称，也不能把当前患者的精确检验数值写成历史病例必须同值的条件。每个项目只写一个可独立核验的状态，不要用“伴”“合并”“和”“、”把两个状态连成一个名称。每条比较条件必须给出priority：医生问题直接询问的状态写primary，其余写support。'},Plan,trace),req,trace)

    @staticmethod
    def repair_plan_topics(plan,trace):
        """Apply the deterministic topic repair and record it next to the plan."""
        repaired,repairs=repair_plan(plan)
        if repairs:
            trace.save('01a_plan_topic_repairs',repairs)
        return repaired

    async def prepare(self,req):
        """Plan concurrently with the caller's RAG, then resume with its result.

        Opaque, short-lived tokens bind the plan to this exact patient and question.
        Clients cannot supply a model plan or reuse a plan for changed context.
        """
        req=self.source_request(req)
        self.expire_plans()
        trace=self.trace(req)
        result=PlanResponse(request_id=req.request_id,trace_id=trace.trace_id,status='FAILED',mode=self.s.mode)
        try:
            async with asyncio.timeout(min(req.timeout_ms or self.s.timeout_ms,self.s.max_timeout_ms)/1000):
                self.validate_source_scope(req)
                async with trace.stage('planner'):
                    plan=await self.plan(req,trace)
                    trace.save('01_case_plan',plan)
            result.plan=plan
            if not plan.need_case_experience:
                result.status='NOT_NEEDED'
            elif len(self.prepared)>=256:
                result.status='FAILED'
            else:
                token=uuid4().hex
                self.prepared[token]={'plan':plan,'trace':trace,'identity':self.plan_identity(req),
                    'expires':monotonic()+self.s.max_timeout_ms/1000,'request_id':req.request_id}
                result.status='PLANNED';result.plan_token=token
        except TimeoutError:
            result.status='TIMEOUT'
        except Exception as exc:
            trace.save('failure',{'type':type(exc).__name__,'code':'PLANNING_FAILED'})
        trace.save('prepared_response',result)
        if result.status!='PLANNED':
            trace.finish(BuildResponse(request_id=req.request_id,trace_id=trace.trace_id,status=result.status,mode=self.s.mode))
        return result

    def trace(self, req):
        trace=Trace(self.s.runs_dir, req.request_id, self.s)
        trace.save('00_question',req)
        for stage in STAGES:
            trace.save(stage,{'skipped':True})
        trace.save('09_fixed_knowledge',req.fixed_knowledge)
        return trace

    async def build(self, req, trace=None):
        req=self.source_request(req)
        self.expire_plans()
        prepared_plan=None
        if req.plan_token:
            entry=self.prepared.get(req.plan_token)
            if not entry or entry['identity']!=self.plan_identity(req):
                trace=trace or self.trace(req)
                response=BuildResponse(request_id=req.request_id,trace_id=trace.trace_id,status='FAILED',
                    reason='预规划已失效或不属于当前患者上下文',mode=self.s.mode)
                trace.finish(response)
                return response
            self.prepared.pop(req.plan_token)
            prepared_plan=entry['plan'];trace=entry['trace']
            trace.save('00_question',req)
            trace.save('09_fixed_knowledge',req.fixed_knowledge)
        trace=trace or self.trace(req)
        response=BuildResponse(request_id=req.request_id,trace_id=trace.trace_id,status='FAILED',mode=self.s.mode)
        budget=min(req.timeout_ms or self.s.timeout_ms,self.s.max_timeout_ms)
        try:
            async with asyncio.timeout(budget/1000) as build_timeout:
                self.validate_source_scope(req)
                current_input(req)
                req=await self.resolve_fixed_knowledge(req,trace)
                response=await self._build(req,trace,prepared_plan,build_timeout=build_timeout)
        except RecallTimeout as exc:
            response.status='TIMEOUT';response.reason='病例召回超时，本次未生成可用经验包。'
            trace.save('failure',{'type':type(exc).__name__,'code':'RECALL_TIMEOUT'})
        except TimeoutError:
            response.status='TIMEOUT';response.reason='病例经验生成超时，本次未生成可用经验包。'
        except httpx.TimeoutException as exc:
            response.status='TIMEOUT';response.reason='模型服务响应超时，本次未生成可用经验包。'
            trace.save('failure',{'type':type(exc).__name__,'code':'MODEL_SERVICE_TIMEOUT'})
        except Exception as exc:
            failure={'type':type(exc).__name__,'code':str(exc) if isinstance(exc,(ServiceError,BoundaryError)) else 'DEPENDENCY_OR_VALIDATION_ERROR'}
            if isinstance(exc,ServiceError) and isinstance(exc.details,dict) and exc.details:
                failure['dependency_details']=exc.details
            trace.save('failure',failure)
            response.reason=('病例经验未通过校验：'+str(exc)+'。本次未生成可用经验包。') if isinstance(exc,BoundaryError) else '病例经验生成失败，服务调用或输出校验未通过。本次未生成可用经验包。'
        response.diagnostics=getattr(trace,'diagnostics',{})
        response.decision_points=getattr(trace,'decision_points',[])
        response.decision_episodes=getattr(trace,'decision_episodes',[])
        response.provenance.update(data_source=self.s.public()['source_name'],analysis_scope=req.analysis_scope)
        if self.retrospective:
            from .summary_source import LIMITATIONS
            response.provenance['limitations']=LIMITATIONS
        trace.finish(response)
        return response

    @asynccontextmanager
    async def recall_stage(self, trace, build_timeout=None):
        loop = asyncio.get_running_loop()
        when = build_timeout.when() if build_timeout is not None else None
        remaining = when - loop.time() if when is not None else None
        if remaining is not None:
            if remaining <= 0:
                raise TimeoutError
            build_timeout.reschedule(None)
        try:
            async with trace.stage('recall'):
                async with asyncio.timeout(self.s.recall_timeout_ms / 1000):
                    yield
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise RecallTimeout from exc
        finally:
            if remaining is not None:
                build_timeout.reschedule(loop.time() + remaining)

    async def _build(self, req, trace,prepared_plan=None, *, build_timeout=None):
        self.validate_source_scope(req)
        if req.experience_recall_mode=='broad':
            from .broad_experience import build
            return await build(self,req,trace,build_timeout=build_timeout)
        trace.diagnostics={'score_kind':'rerank_relevance','min_score':self.s.rerank_min_score}
        def result(status,reason='',bundle=None,cases=None):
            provenance={'data_source':self.s.public()['source_name'],'analysis_scope':req.analysis_scope}
            if self.retrospective:
                from .summary_source import LIMITATIONS
                provenance['limitations']=LIMITATIONS
            if cases:
                provenance.update({'case_ids':[c.case_id for c in cases],
                            'anchor_times':{c.case_id:c.anchor_time.isoformat() for c in cases},
                            'source_refs':[{'case_id':u['case_id'],'event_ref':e['event_id'],**ref}
                                           for u in bundle.case_evidence_units for e in u['events'] for ref in e['source_refs']]})
            return BuildResponse(request_id=req.request_id,trace_id=trace.trace_id,status=status,
                                 case_useful=status=='READY',reason=reason,case_experience_bundle=bundle,
                                 provenance=provenance,mode=self.s.mode)
        plan=prepared_plan
        if plan is None:
            async with trace.stage('planner'):
                plan=await self.plan(req,trace)
                trace.save('01_case_plan',plan)
        if not plan.need_case_experience:
            return result('NOT_NEEDED','历史病例对当前任务没有明显增量')
        goals={g.value for g in plan.case_goals}
        async with self.recall_stage(trace,build_timeout):
            query=' '.join([plan.case_utility_query,req.doctor_question,req.current_patient_key_context.patient_summary,*plan.focus])
            context=req.current_patient_key_context
            # Recall compares known patient state. A requested outcome ("will improve?")
            # must not become a target state simply because it appears in the question.
            state_query=' '.join([context.patient_summary,context.recent_course,*context.current_key_issues,
                                  *context.current_treatments,*context.organ_support,*plan.focus])
            if self.retriever:
                cases=await self.retriever.search(req,plan,trace)
            else:
                cases=await asyncio.to_thread(self.index.search,state_query,req.query_patient_id,'synthetic' if self.s.mode=='demo' else 'clinical',20)
                cases=[c for c in cases if c.patient_id not in req.excluded_patient_ids]
            trace.save('02_top20_cases',cases)
            trace.diagnostics['recalled_count']=len(cases)
        if not cases:
            return result('NO_USABLE_CASE','没有有来源依据的候选')
        async with trace.stage('rerank'):
            ranking=cases if self.retriever else await self.models.rerank(query,cases,trace)
            trace.save('03_reranked_cases',ranking)
            eligible=[c for c in ranking if self.s.rerank_min_score is None or c.rerank_score>=self.s.rerank_min_score]
            cases=eligible
            trace.diagnostics.update({'above_min_score_count':len(eligible),'candidate_count':len(cases),
                # matcher_rank is the interface's own position before the bridge dropped any
                # candidate.  It is carried here so the page can show "第N位 · 接口第M位";
                # enumerating this already-filtered list would renumber C to 2 after B is
                # rejected.  Local/history paths leave it None instead of faking a rank.
                'candidate_cases':[{'case_id':c.case_id,'anchor_time':c.anchor_time.isoformat(),
                                    'rerank_score':c.rerank_score,'matcher_rank':c.matcher_rank} for c in cases]})
            trace.save('rerank_filter',trace.diagnostics)
        if not cases:
            return result('NO_USABLE_CASE','重排分数下限筛选后没有候选')
        # Fetch bounded candidates only; future is held locally and never passed to applicability.
        async with trace.stage('timeline_fetch'):
            reads=await asyncio.gather(*(self.raw.get(c.case_id) for c in cases),return_exceptions=True)
            timelines={}; partitions={}; safe=[]; rejected=[]
            excluded=set(req.excluded_patient_ids)|{req.query_patient_id}
            for case, timeline in zip(cases,reads):
                try:
                    if isinstance(timeline,BaseException):
                        raise BoundaryError('病例来源读取失败')
                    if timeline.case_id!=case.case_id or timeline.patient_id!=case.patient_id or timeline.patient_id in excluded:
                        raise BoundaryError('病例身份不一致或命中当前患者')
                    if timeline.dataset!=('synthetic' if self.s.mode=='demo' else 'clinical'):
                        raise BoundaryError('数据集隔离失败')
                    past,future=split(timeline,case.anchor_time,allow_retrospective=self.retrospective,
                                      strict_availability=req.analysis_scope=='strict_historical')
                    if snapshot_hash(past)!=case.snapshot_hash:
                        raise BoundaryError('Anchor 前源版本已变化，请刷新病例来源后重试')
                    timelines[case.case_id]=timeline;partitions[case.case_id]=(past,future);safe.append(case)
                except BoundaryError as exc:
                    rejected.append({'case_id':case.case_id,'reason':str(exc)})
            cases=safe;trace.save('timeline_rejections',rejected)
            trace.save('raw_timelines',list(timelines.values()))
        if not cases:
            return result('NO_USABLE_CASE','没有通过来源核验的病例')
        async with trace.stage('applicability'):
            topics=comparison_topics(plan)
            selected_past={case.case_id:model_past(case,topics) for case in cases}
            current_book=current_observation_book(req)
            trace.save('applicability_current_observations',list(current_book.values()))
            async def check(batch):
                past_payloads={case.case_id:selected_past[case.case_id] for case in batch}
                past_books={cid:past_observation_book(payload) for cid,payload in past_payloads.items()}
                payload={**current_input(req),'CURRENT_PATIENT':{'observations':list(current_book.values())},
                    'plan':dump(plan),'comparison_topics':topics,
                    'cases':[{'case_id':cid,'anchor_time':past_payloads[cid]['anchor_time'],
                        'past_observations':list(book.values()),
                        'missing_information':'只有 Anchor 前有界原文，遗漏不代表阴性或正常。'} for cid,book in past_books.items()]}
                feedback=[]
                for attempt in range(2):
                    try:
                        out=await self.models.call('applicability',payload,SourceApplicabilityBatch,trace)
                        exact_ids(out.cases,batch)
                        checked=[];rejections=[]
                        for item in out.cases:
                            value,errors=bind_source_selections(item,req,past_payloads[item.case_id],topics,current_book,past_books[item.case_id])
                            value.source_validation_errors=errors
                            checked.append(value)
                            rejections.extend({'case_id':item.case_id,**error} for error in errors)
                    except (BoundaryError,ValidationError) as exc:
                        error=exc.errors(include_input=False,include_context=False,include_url=False) if isinstance(exc,ValidationError) else str(exc)
                        feedback.append({'attempt':attempt+1,'error':error,'case_ids':[c.case_id for c in batch]})
                        trace.save('applicability_validation_'+hashlib.sha256(batch[0].case_id.encode()).hexdigest()[:12],feedback)
                        if attempt:raise
                        payload={**payload,'validation_feedback':error,
                            'correction_instruction':'修正JSON结构、来源和项目校验错误，只返回输入病例及comparison_topics中的项目。无明确两侧原文时改为 UNKNOWN，不可补写未记录状态，不得读取历史未来。',
                            **({'previous_output':dump(out)} if not isinstance(exc,ValidationError) else {})}
                        continue
                    batch_key=hashlib.sha256(batch[0].case_id.encode()).hexdigest()[:12]
                    trace.save('applicability_source_rejections_'+batch_key,rejections)
                    if rejections and not attempt:
                        checked,repair=await recheck_applicability_references(
                            self.models,trace,payload,req,topics,current_book,past_payloads,past_books,checked,rejections)
                        trace.save('applicability_reference_correction_'+batch_key,repair)
                    return [enforce_requirements(value,plan) for value in checked]
            parts=await asyncio.gather(*(check(b) for b in batches(cases,2)),return_exceptions=True)
            checks=[]
            for part in parts:
                if not isinstance(part,BaseException): checks.extend(part)
            trace.save('04_applicability',checks)
            trace.primary_case_topics={rule.topic for rule in plan.comparison_requirements
                                       if rule.priority=='primary' and rule.topic in plan.focus}
            trace.verified_case_topics={(check.case_id, topic) for check in checks
                                        if check.usable and not check.fatal_mismatch
                                        for topic in check.eligible_topics}
            trace.diagnostics.update(comparison_topics=topics,
                applicability_rejected_topic_count=sum(len(item.source_validation_errors) for item in checks),
                comparable_count_by_topic={topic:sum(topic in item.eligible_topics for item in checks) for topic in topics},
                unknown_count_by_topic={topic:sum(any(c.topic==topic and c.relation=='UNKNOWN' for c in item.topic_comparisons) for item in checks) for topic in topics})
            trace.save('applicability_batch_failures',[type(x).__name__ for x in parts if isinstance(x,BaseException)])
            if any(isinstance(x,BaseException) for x in parts):
                trace.errors['applicability']='PartialBatchFailure'
            usable={x.case_id for x in checks if x.usable and not x.fatal_mismatch}
            cases=[c for c in cases if c.case_id in usable]
            trace.diagnostics['comparable_count']=len(cases)
            by_id={x.case_id:x for x in checks}
            # Ordering happens after comparability and before any evidence extraction, so
            # the cases and the final bundle consume the same list.
            cases,priority_audit=order_by_priority(cases,checks,plan)
            trace.save('04b_priority_order',priority_audit)
            # The reordered list is what the evidence and bundle stages consume; it is
            # saved separately so the bridge order in 02_top20_cases stays auditable.
            trace.save('02b_priority_cases',cases)
            # Every eligible case enters the treatment matrix; only evidence extraction is capped.
            evidence_cases = cases[:12]
            trace.diagnostics['evidence_candidate_count'] = len(evidence_cases)
            trace.diagnostics['priority_order']=priority_audit
            trace.diagnostics['primary_verified_count']=sum(row['scope']=='primary_verified' for row in priority_audit)
            trace.diagnostics['partial_similarity_count']=sum(row['scope']=='partial_similarity' for row in priority_audit)
            trace.diagnostics['priority_excluded_count']=sum(row['scope']=='excluded' for row in priority_audit)
            # The page consumes the verified display order and tier; the bridge order the
            # interface returned stays available for traceability.
            bridge_rows=trace.diagnostics.get('candidate_cases',[])
            trace.diagnostics['candidate_cases_bridge_order']=bridge_rows
            trace.diagnostics['candidate_cases']=candidate_display_rows(bridge_rows,checks,priority_audit)
            trace.diagnostics['display_case_count']=sum(1 for row in trace.diagnostics['candidate_cases']
                                                        if row['display_position'])
        if not cases:
            if any(isinstance(x,httpx.TimeoutException) for x in parts):return result('TIMEOUT','可比性判断模型调用超时，未完成候选核验')
            if any(isinstance(x,BaseException) for x in parts):return result('FAILED','可比性判断模型输出未通过校验，未完成候选核验')
            return result('NO_USABLE_CASE','没有与问题相关且通过可比性核验的病例')
        points=DecisionPoints(points=[])
        if 'TREATMENT_PATH' in goals:
            async with trace.stage('decision_points'):
                points=await self.models.call('decision_points',{**current_input(req),'FIXED_KNOWLEDGE':req.fixed_knowledge},DecisionPoints,trace,reasoner=True)
                if not points.points or len({p.id for p in points.points})!=len(points.points):
                    raise BoundaryError('治疗经验缺少有效且唯一的决策点')
        trace.save('06_decision_points',points)
        payloads={};selection_audit={}
        for case in cases:
            past,future=partitions[case.case_id]
            # Response patterns require treatment context even without treatment-path goal.
            filtered=followup_events(future,case.anchor_time,goals,plan.time_horizons)
            selection=select_events(filtered,case.anchor_time,focus=plan.focus)
            filtered_ids={e.event_id for e in filtered}
            excluded=[{'event_id':e.event_id,'selected':False,'critical':is_critical(e),
                       'reason':'outside_requested_horizon_or_goal'} for e in future if e.event_id not in filtered_ids]
            omitted_critical=selection['coverage']['omitted_critical_event_ids']+[e['event_id'] for e in excluded if e['critical']]
            coverage={**selection['coverage'],'all_future_total':len(future),
                      'omitted_critical_event_ids':omitted_critical}
            if omitted_critical:coverage['warning']='部分关键后续事件未进入输入，参见未选事件；不能声称后续资料完整。'
            selection_audit[case.case_id]={'coverage':coverage,'decisions':selection['decisions']+excluded}
            payloads[case.case_id]={'case_id':case.case_id,'anchor_time':case.anchor_time.isoformat(),
                'past_state':selected_past[case.case_id]['past_state'],
                'future_events':selection['events'],
                'future_coverage':coverage,
                'complete_through':(timelines[case.case_id].event_complete_through or timelines[case.case_id].complete_through).isoformat(),
                'topic_comparisons':dump(by_id[case.case_id])['topic_comparisons'],
                'comparable_topics':by_id[case.case_id].eligible_topics,
                'topics_by_goal':{goal:[rule.topic for rule in plan.comparison_requirements
                    if goal in rule.goals and rule.topic in by_id[case.case_id].eligible_topics] for goal in goals}}
        # The treatment matrix may only cite what passed comparability as a treatment item
        # for that case.  The list goes to the decision extraction only, so the evidence
        # stage input keeps its previous shape; an empty list is a valid state.
        treatment_topics_by_case={case.case_id:[rule.topic for rule in plan.comparison_requirements
            if 'TREATMENT_PATH' in rule.goals and rule.topic in by_id[case.case_id].eligible_topics]
            for case in cases}
        episode_batches = [(case_batch, point_batch) for case_batch in batches(cases)
                           for point_batch in batches(points.points, 3)]
        fitted_evidence_batches = list(batches(evidence_cases,self.s.evidence_batch_size))
        input_envelopes = [
            {**current_input(req), 'plan':dump(plan), 'cases':[payloads[c.case_id] for c in batch]}
            for batch in fitted_evidence_batches]
        input_envelopes.extend(
            {**current_input(req), 'decision_points':{'points':[dump(point) for point in point_batch]},
             'cases':[{**payloads[c.case_id],'verified_treatment_topics':treatment_topics_by_case[c.case_id]}
                      for c in case_batch]}
            for case_batch, point_batch in episode_batches)
        try:
            fit_future_inputs(input_envelopes,selection_audit,self.s.max_input_chars)
        finally:
            trace.save('future_selection_audit',selection_audit)
        episodes=[]
        topic_rejections=[]
        if episode_batches:
            async with trace.stage('decision_episodes'):
                async def episode(batch, batch_points):
                    out=await self.models.call('episodes',{**current_input(req),'decision_points':{'points':[dump(point) for point in batch_points]},
                        'cases':[{**compact_episode_case(payloads[c.case_id]),
                                  'verified_treatment_topics':treatment_topics_by_case[c.case_id]}
                                 for c in batch]},EpisodeBatch,trace)
                    expected={(c.case_id,p.id) for c in batch for p in batch_points}
                    actual=[(e.case_id,e.decision_point_id) for e in out.episodes]
                    if len(actual)!=len(expected) or set(actual)!=expected:
                        raise BoundaryError('决策点与病例笛卡尔积不完整')
                    values=[]
                    for ep in out.episodes:
                        data=payloads[ep.case_id];timeline=timelines[ep.case_id]
                        ep,note=accept_episode_topic(ep,data['comparable_topics'],
                                                     treatment_topics_by_case[ep.case_id])
                        if note=='topic_outside_comparable_topics':
                            topic_rejections.append({'case_id':ep.case_id,
                                'decision_point_id':ep.decision_point_id,
                                'topic':ep.comparison_topic,
                                'comparable_topics':list(data['comparable_topics'])})
                        ev={e['event_id']:e for e in data['past_state']+data['future_events']}
                        allowed_sources={r['source_id']:r['quote'] for e in ev.values() for r in e['source_refs']}
                        if not set(ep.source_refs)<=allowed_sources.keys():
                            raise BoundaryError('决策来源无效')
                        if ep.decision_documented and (not ep.documented_reason or not any(ep.documented_reason in allowed_sources[k] for k in ep.source_refs)):
                            raise BoundaryError('决策理由未按原文记录')
                        if not ep.decision_documented and ep.documented_reason:
                            raise BoundaryError('未记录决策不能补写理由')
                        for ref in [ep.action_event_ref,ep.next_major_action_ref,*ep.co_intervention_refs]:
                            if ref and (ref not in ev or ev[ref]['kind']!='treatment' or not set(ep.source_refs)&{r['source_id'] for r in ev[ref]['source_refs']}):
                                raise BoundaryError('决策治疗引用未绑定')
                        if ep.action_event_ref is None and ep.action_category!='DEFER_OR_NONE':
                            raise BoundaryError('记录治疗行动必须有治疗引用')
                        non_action=ev.get(ep.non_action_event_ref) if ep.non_action_event_ref else None
                        if ep.non_action_event_ref and (ep.action_event_ref or not non_action
                                or non_action['action_status'] not in {'NOT_PERFORMED','PLANNED','CANCELLED'}
                                or not set(ep.source_refs)&{r['source_id'] for r in non_action['source_refs']}):
                            raise BoundaryError('未实施或计划治疗引用未绑定')
                        deferred=bool(non_action and re.match(
                            r'\s*(?:明确)?(?:决定(?:暂缓|不(?:予|行|使用|实施))|暂缓)',non_action['text']))
                        if ep.decision_documented and not ep.action_event_ref and not deferred:
                            raise BoundaryError('未见行动不能推断为明确暂缓决定')
                        action=next((e for e in timeline.events if e.event_id==ep.action_event_ref),None)
                        if action and (timeline.dataset!='synthetic' or action.time_basis in {'summary_event_date','document_timestamp'}):
                            if action.action_status not in {'EXECUTED','CONTINUED','STOPPED'}:
                                raise BoundaryError('未实施或未知状态不能作为已实施治疗')
                            if action.action_status=='STOPPED' and ep.action_category!='STOP':
                                raise BoundaryError('停止治疗不能标为实施或继续治疗')
                        value=dump(ep)
                        value['comparability_note']=note
                        if action:
                            value['record_status']='DOCUMENTED_ACTION'
                            value['action']=action.text
                        elif non_action:
                            value['record_status']='DOCUMENTED_DEFERRED' if deferred else non_action['action_status']
                            value['action']=non_action['text']
                        else:
                            value['record_status']='NO_ACTION_RECORDED'
                            value['action']='未见行动记录，不能证明未实施或明确暂缓。'
                        precise_time=action and can_use_hourly_event(timeline,action) and (
                            timeline.dataset=='synthetic' or action.action_status in {'EXECUTED','CONTINUED','STOPPED'})
                        if precise_time:
                            value.update(decision_windows(timeline,action.occurred_at,action.event_id))
                            value['window_basis']='documented_action_time';value['decision_time']=action.occurred_at.isoformat()
                        else:
                            value.update({f'state_{h}h':{'missing':True,'reason':'未记录行动或决策时点，不能构造治疗后窗口'} for h in (6,24,48,72)})
                            value['window_basis']=None;value['decision_time']=None
                        value['censoring']={'complete_through':(timeline.event_complete_through or timeline.complete_through).isoformat()}
                        values.append(value)
                    return values
                parts=await asyncio.gather(*(episode(batch, batch_points) for batch, batch_points in episode_batches),
                                           return_exceptions=True)
                episodes=[value for part in parts if not isinstance(part,BaseException) for value in part]
                failures=[type(part).__name__ for part in parts if isinstance(part,BaseException)]
                trace.save('decision_episode_coverage', {
                    'expected':len(cases)*len(points.points),'validated':len(episodes),
                    'failed_batches':failures,
                })
                trace.save('decision_episode_topic_rejections',topic_rejections)
                if failures:
                    trace.save('07_decision_episodes',episodes)
                    raise next(part for part in parts if isinstance(part,BaseException))
                records=[]
                for value in episodes:
                    case_payload=payloads[value['case_id']]
                    sources={ref['source_id']:ref for event in case_payload['past_state']+case_payload['future_events']
                             for ref in event['source_refs']}
                    records.append(DecisionEpisodeRecord(
                        **{key:value[key] for key in ('case_id','decision_point_id','comparison_topic','comparable',
                            'comparability_note','record_status','action','documented_reason','action_event_ref','non_action_event_ref','decision_time')},
                        source_refs=[sources[key] for key in dict.fromkeys(value['source_refs'])],
                        hour_windows={str(hours):value[f'state_{hours}h'] for hours in (6,24,48,72)},
                        complete_through=value['censoring']['complete_through']))
                trace.decision_points=points.points
                trace.decision_episodes=records
        trace.save('07_decision_episodes',episodes)
        cases=[c for c in evidence_cases if payloads[c.case_id]['future_events']]
        trace.diagnostics['with_followup_count']=len(cases)
        if not cases:return result('NO_USABLE_CASE','没有在比较时点后指定观察窗内有日期事件的病例')
        async with trace.stage('evidence'):
            async def extract(batch):
                evidence_input={**current_input(req),'plan':dump(plan),'cases':[payloads[c.case_id] for c in batch]}
                schema_corrected=False
                try:
                    out=await self.models.call('evidence',evidence_input,SliceBatch,trace)
                except ValidationError as exc:
                    schema_corrected=True
                    errors=exc.errors(include_input=False,include_context=False,include_url=False)
                    trace.save('evidence_schema_rejections_'+uuid4().hex[:12],errors)
                    allowed_topics_by_field={
                        case['case_id']:{field:case['topics_by_goal'].get(goal,[]) if goal in goals else []
                                         for field,goal in SLICE_GOALS.items()}
                        for case in evidence_input['cases']
                    }
                    out=await self.models.call('evidence',{**evidence_input,
                        'validation_feedback':errors,
                        'allowed_topics_by_field':allowed_topics_by_field,
                        'correction_instruction':'修正JSON结构及字段容量错误。逐病例按 allowed_topics_by_field 填写经验，空列表对应的经验字段必须为 []，其余字段只允许列出的比较项目。单条陈述引用过多时按有依据的事实拆分，保留每条必需来源。'},SliceBatch,trace)
                exact_ids(out.cases,batch)
                invalid={};details={}
                for item in out.cases:
                    try:validate_slice(item,payloads[item.case_id],goals)
                    except BoundaryError as exc:
                        invalid[item.case_id]=str(exc)
                        if getattr(exc,'details',None):details[item.case_id]=exc.details
                if invalid and not schema_corrected:
                    trace.save('evidence_reference_rejections_'+uuid4().hex[:12],
                        {'validation_feedback':invalid,'validation_details':details})
                    out=await self.models.call('evidence',{**current_input(req),'plan':dump(plan),
                        'cases':[payloads[c.case_id] for c in batch],
                        'validation_feedback':invalid,'validation_details':details,'previous_output':dump(out),
                        'correction_instruction':'修正引用校验错误。每条经验必须含 future_events 中的事件，不得把 Anchor 前的风险信号当作随后发生的风险。仅有 Past 的内容移到 limitations。不要补造事实或引用。'},SliceBatch,trace)
                    exact_ids(out.cases,batch)
                for item in out.cases:
                    validate_slice(item,payloads[item.case_id],goals)
                    coverage=payloads[item.case_id]['future_coverage']
                    if coverage['omitted_count'] or coverage['all_future_total']>coverage['total']:
                        item.limitations.append(coverage['warning'] or '后续记录因预算或目标范围未全部纳入；缺失不代表正常。')
                return out.cases
            evidence_batches = [[c for c in batch if c in cases] for batch in fitted_evidence_batches]
            tasks={asyncio.create_task(extract(batch)):batch for batch in evidence_batches if batch}
            pending=set(tasks);parts=[];valid_count=0;deadline=None
            stop_code='BUILD_INTERRUPTED'
            stop_reason='构建中断或总时限耗尽，未收集此任务的证据'
            try:
                while pending:
                    wait_budget=None if deadline is None else max(0,deadline-monotonic())
                    done,pending=await asyncio.wait(pending,timeout=wait_budget,return_when=asyncio.FIRST_COMPLETED)
                    if not done:
                        stop_code='EVIDENCE_GRACE_EXPIRED'
                        stop_reason='已获得至少3例有效证据，其余任务未在后续等待预算内纳入'
                        break
                    for task in done:
                        try:
                            values=task.result();parts.append(values);valid_count+=len(values)
                        except Exception as exc:parts.append(exc)
                    if valid_count>=3 and deadline is None:deadline=monotonic()+self.s.evidence_grace_seconds
            finally:
                unfinished=[{'case_id':case.case_id,'reason':stop_reason,'reason_code':stop_code,
                             'validated_case_count_at_stop':valid_count}
                            for task in pending for case in tasks[task]]
                trace.diagnostics['evidence_unfinished_count']=len(unfinished)
                trace.save('evidence_unfinished_cases',unfinished)
                for task in pending:task.cancel()
                if pending:await asyncio.gather(*pending,return_exceptions=True)

            slices=[]
            for part in parts:
                if not isinstance(part,BaseException): slices.extend(part)
            trace.save('05_case_evidence',slices)
            trace.save('evidence_batch_failures',[type(x).__name__ for x in parts if isinstance(x,BaseException)])
            if any(isinstance(x,BaseException) for x in parts):
                trace.errors['evidence']='PartialBatchFailure'
            ids={x.case_id for x in slices};cases=[c for c in cases if c.case_id in ids]
            trace.diagnostics['evidence_case_count']=len(cases)
        if not cases:
            if any(isinstance(x,httpx.TimeoutException) for x in parts):return result('TIMEOUT','证据提炼模型调用超时，未完成后续经验生成')
            if any(isinstance(x,BaseException) for x in parts):return result('FAILED','证据提炼输出或引用校验失败，未生成足够的可用证据')
            return result('NO_USABLE_CASE','没有可追溯的后续经验')
        selected_case_ids={case.case_id for case in cases}
        episodes=[episode for episode in episodes if episode['case_id'] in selected_case_ids]
        units=units_from(slices,payloads)
        if self.retrospective:
            # Repeated event metadata adds no evidence. Keep the date basis and every
            # original source reference, quote and version; full events remain in trace.
            keep={'event_id','kind','occurred_at','relative_hours','relative_days','date_precision',
                  'time_basis','treatment_ref','source_refs'}
            for unit in units:
                unit['events']=[{k:v for k,v in event.items() if k in keep} for event in unit['events']]
            # Reserve room for model patterns and mandatory source limitations.
            unit_budget=int(self.s.max_bundle_chars*.72)
            selected,size,policy,costs=select_cases_within_budget(cases,units,unit_budget)
            trace.save('aggregation_budget',{'unit_budget':unit_budget,'selected_unit_chars':size,
                'available_cases':len(cases),'selected_cases':[c.case_id for c in selected],
                'selection_policy':policy,'cost_by_case':costs})
            if not selected:return result('NO_USABLE_CASE','输出预算内无法保留任何病例的完整引用证据')
            selected_ids={c.case_id for c in selected}
            cases=selected
            slices=[item for item in slices if item.case_id in selected_ids]
            units=[u for u in units if u['case_id'] in selected_ids]
            episodes=[ep for ep in episodes if ep['case_id'] in selected_ids]
            trace.diagnostics['aggregated_case_count']=len(cases)
        async with trace.stage('aggregate'):
            aggregate_input={**current_input(req),'plan':dump(plan),
                'allowed_evidence_by_field':aggregation_reference_contract(units,goals),
                'citation_coverage':aggregation_coverage_contract(units,goals),
                'case_summaries':[{'case_id':s.case_id,'relevant_similarity':s.relevant_similarity,'important_differences':s.important_differences,'limitations':s.limitations} for s in slices],'evidence_units':units,'decision_episodes':episodes,
                'evidence_topics':{unit['id']:unit.get('comparison_topic','') for unit in units},
                'pre_anchor_ref_map':{f'{c.case_id}/{e["event_id"]}':{**e,
                    'comparable_topics':[comparison.topic for comparison in by_id[c.case_id].topic_comparisons
                                         if comparison.topic in by_id[c.case_id].eligible_topics and comparison.past_event_ref==e['event_id']]}
                    for c in cases for e in selected_past[c.case_id]['past_state']
                    if e['event_id'] in {comparison.past_event_ref for comparison in by_id[c.case_id].topic_comparisons
                                        if comparison.topic in by_id[c.case_id].eligible_topics}}}
            bundle=await self.models.call('aggregate',aggregate_input,Bundle,trace,reasoner=True)
            try:validate_bundle(bundle,units,cases,goals,aggregate_input['pre_anchor_ref_map'])
            except BoundaryError as exc:
                feedback={'code':str(exc),'retry_limit':1,'details':getattr(exc,'details',None)}
                trace.save('aggregate_validation_feedback',feedback)
                bundle=await self.models.call('aggregate',{**aggregate_input,
                    'validation_feedback':str(exc),'validation_details':feedback['details'],'previous_output':dump(bundle),
                    'correction_instruction':'按校验反馈重写聚合结果，仅填写 case_goals 已启用字段，未启用数组必须为空。所有病例和证据引用仍需绑定输入；不增加新事实。每个模式的 evidence_refs 只能取 evidence_topics 中 comparison_topic 与该模式 comparison_topic 完全相同的编号；不同项目不能合并不成同一个模式，必要时拆成多个模式或单例观察。'},Bundle,trace,reasoner=True)
                if self.retrospective and str(exc) == '对比分支引用未提供或属于其他可比项目的 Anchor 前状态':
                    removed = prune_unbound_contrastive_patterns(bundle, aggregate_input['pre_anchor_ref_map'])
                    trace.save('aggregate_contrastive_prune', {'removed': removed})
                validate_bundle(bundle,units,cases,goals,aggregate_input['pre_anchor_ref_map'])
            if self.retrospective:
                from .summary_source import LIMITATIONS
                bundle.limitations=list(dict.fromkeys([*bundle.limitations,*LIMITATIONS]))
            coverage_warnings=[payloads[c.case_id]['future_coverage']['warning'] for c in cases
                               if payloads[c.case_id]['future_coverage']['warning']]
            bundle.limitations=list(dict.fromkeys([*bundle.limitations,*coverage_warnings]))
            trace.save('08_case_experience_bundle',bundle)
        if not bundle.case_useful:
            return result('NO_USABLE_CASE','聚合未发现可信的增量经验')
        if len(bundle.model_dump_json())>self.s.max_bundle_chars:
            return result('NO_USABLE_CASE','经验包超出精简输出预算，未向最终模型传递长病历')
        async with trace.stage('bundle_guard'):
            guard=await self.models.call('guard',{**current_input(req),'FIXED_KNOWLEDGE':req.fixed_knowledge,
                'CASE_EXPERIENCE':{'case_evidence_units':units},'DRAFT':bundle.model_dump(mode='json',exclude={'case_evidence_units'})},Guard,trace)
            trace.save('bundle_guard',guard)
            if not guard.passed():
                raise BoundaryError('经验包证据检查未通过')
        return result('READY',bundle=bundle,cases=cases)

    async def prepare_source_hints(self, bundle, trace):
        if not self.retrospective:
            return
        events = list(eligible_events(bundle, getattr(trace, 'verified_case_topics', set()),
                                      getattr(trace, 'primary_case_topics', set())))[:12]
        if not events:
            return
        try:
            async with asyncio.timeout(min(3, self.s.answer_timeout_ms / 20000)):
                keys = {(u['case_id'], day) for u, _, day in events}
                originals = await self.raw.get_original_fields(keys)
                hints = await asyncio.to_thread(source_hints, events, originals)
        except Exception as exc:
            trace.save('source_hint_audit', {'skipped':type(exc).__name__})
            return
        trace.save('source_hint_audit', {'events':len(events), 'hints':hints})
        if hints:
            bundle['original_citation_hints'] = [
                {k:h[k] for k in ('case_id','evidence_id','topic','day','quote')} for h in hints]

    async def bind_literal_original(self, bundle, trace):
        """Find a complete original sentence overlapping a selected observation."""
        choices = [(unit, event) for unit in bundle['case_evidence_units']
                   for event in unit.get('events', []) if event.get('occurred_at')]
        keys = {(unit['case_id'], event['occurred_at'][:10]) for unit, event in choices}
        originals = await self.raw.get_original_fields(keys) if keys else {}
        best = None
        score = 11
        for unit, event in choices:
            day = event['occurred_at'][:10]
            claim = re.sub(r'\s+', '', unit['text'])[:500]
            for record in originals.get((unit['case_id'], day), []):
                for sentence in re.split(r'(?<=[。！？；])|\n', record['text']):
                    sentence = sentence.strip()
                    if not 12 <= len(sentence) <= 220:
                        continue
                    overlap = SequenceMatcher(None, claim, re.sub(r'\s+', '', sentence),
                                              autojunk=False).find_longest_match().size
                    if overlap <= score:
                        continue
                    score = overlap
                    best = (unit, event, record, sentence)
        if best is None:
            # A summary-derived observation is often a paraphrase, so a character overlap
            # may never reach the threshold. Ask the model to select a candidate sentence
            # and accept it only when it is copied verbatim from that case and day.
            best = await self.select_literal_sentence(choices, originals, trace)
        if best is None:
            return None
        unit, event, record, sentence = best
        reference = {'source_id':f"original-{record['record_id']}-{record['field']}",
                     'quote':sentence,'record_id':str(record['record_id']),
                     'field':record['field'],'version':record['sha256'],
                     'source_system':'raw_database','verification_status':'original_record'}
        grounded = {**unit, 'text':sentence, 'events':[{**event, 'text':sentence, 'source_refs':[reference]}],
                    'event_refs':[event['event_id']], 'source_refs':[reference['source_id']],
                    'source_support':{'scope':'same-case same-day literal original sentence'}}
        trace.save('literal_original_binding', {'unit_id':unit['id'],'date':event['occurred_at'][:10],
                                               'source_ref':reference,'overlap_chars':score})
        return {'case_useful':True,'case_evidence_units':[grounded]}

    async def select_literal_sentence(self, choices, originals, trace):
        """Ask the model to pick one candidate sentence; accept only a verbatim copy.

        Character overlap alone cannot bind a summary observation that was paraphrased,
        but the sentence must still exist verbatim in the same case and day, so the
        selection is verified against the candidate list before it is used.
        """
        candidates={}
        for unit, event in choices:
            day=event['occurred_at'][:10]
            claim=re.sub(r'\s+','',unit['text'])[:500]
            rows=[]
            for record in originals.get((unit['case_id'],day),[]):
                for sentence in re.split(r'(?<=[。！？；])|\n',record['text']):
                    sentence=sentence.strip()
                    if not 12<=len(sentence)<=220:continue
                    overlap=SequenceMatcher(None,claim,re.sub(r'\s+','',sentence)
                                            ,autojunk=False).find_longest_match().size
                    rows.append((overlap,event,record,sentence))
            if not rows:continue
            rows.sort(key=lambda row:-row[0])
            entry=candidates.setdefault(unit['id'],{'unit':unit,'rows':[]})
            seen={row[3] for row in entry['rows']}
            entry['rows'].extend(row for row in rows[:6] if row[3] not in seen)
        if not candidates:
            return None
        request={'UNITS':[{'unit_id':unit_id,'case_id':entry['unit']['case_id'],
                           'observation':entry['unit']['text'][:300],
                           'candidates':[row[3] for row in entry['rows']]}
                          for unit_id,entry in candidates.items()]}
        try:
            selected=await self.models.call('literal_sentence',request,LiteralSentence,trace,compact_json=True)
        except Exception:
            return None
        entry=candidates.get(selected.unit_id)
        if entry is None or not selected.sentence.strip():
            return None
        for _,event,record,sentence in entry['rows']:
            if sentence==selected.sentence.strip():
                trace.save('literal_sentence_selection',{'unit_id':selected.unit_id,'sentence':sentence,
                    'candidate_count':len(entry['rows']),'reason':selected.reason})
                return entry['unit'],event,record,sentence
        trace.save('literal_sentence_selection_rejected',{'unit_id':selected.unit_id,
            'sentence':selected.sentence[:120]})
        return None

    async def try_literal_original(self, draft, bundle, payload, trace, answer_deadline):
        remaining = answer_deadline.when() - asyncio.get_running_loop().time()
        if not self.retrospective:
            return None
        verified_topics = getattr(trace, 'verified_case_topics', set())
        units = [unit for unit in bundle['case_evidence_units']
                 if (unit['case_id'], unit.get('comparison_topic')) in verified_topics]
        if not units:
            trace.save('literal_original_skipped', {'reason':'no_verified_comparison_topic'})
            return None
        bundle = {**bundle, 'case_evidence_units':units}
        if remaining <= 5:
            trace.save('literal_original_skipped', {'reason':'insufficient_answer_budget'})
            return None
        try:
            # Leave time to return the already verified ordinary answer.
            async with asyncio.timeout(min(remaining - 2, 60)):
                literal_bundle = (bundle if literal_original_observation(bundle)
                                  else await self.bind_literal_original(bundle,trace))
                literal_text = literal_original_observation(literal_bundle) if literal_bundle else None
                if not literal_text:
                    trace.save('literal_original_skipped', {'reason':'no_bound_original_sentence'})
                    return None
                literal = AnswerDraft(answer=draft.answer + '\n\n' + literal_text)
                trace.save('11_literal_original_draft', literal)
                guard = await self.models.call(
                    'guard', {**payload, 'CASE_EXPERIENCE':literal_bundle, 'DRAFT':literal.answer}, Guard, trace)
                trace.save('12_literal_original_guard', guard)
                if not guard.passed():
                    return None
                issues = await self.check_original_case_facts(literal.answer,literal_bundle,trace)
                trace.save('literal_original_fact_rejections',issues)
                if not issues:
                    return literal, literal_bundle
        except Exception as exc:
            trace.save('literal_original_check_failed',{'type':type(exc).__name__})
        return None

    async def check_original_case_facts(self, draft, bundle, trace):
        if not self.retrospective or bundle is None:
            return {}
        units = [unit for unit in bundle['case_evidence_units'] if mentions_id(draft, unit['id'])]
        unit_dates = {
            unit['id']: sorted({event['occurred_at'][:10] for event in unit.get('events', [])})
            for unit in units
        }
        keys = {(unit['case_id'], day) for unit in units for day in unit_dates[unit['id']]}
        originals = await self.raw.get_original_fields(keys) if keys else {}
        issues = {
            unit['id'] for unit in units if not any(
                originals.get((unit['case_id'], day)) for day in unit_dates[unit['id']]
            )
        }
        if issues:
            trace.save('original_fact_guard_missing_fields', {'evidence_ids': sorted(issues)})

        claims = unsupported_cited_measurements(draft, units, unit_dates, originals)
        if claims:
            trace.save('original_fact_guard_literal_rejections', {'claims': sorted(claims)})
        present = [unit for unit in units if unit['id'] not in issues]

        async def check(group, partial=False, check_unattributed=False):
            group_keys = {(unit['case_id'], day) for unit in group for day in unit_dates[unit['id']]}
            ids = [unit['id'] for unit in group]
            payload = {
                'DRAFT': draft,
                'CITED_UNITS': [{'id': unit['id'], 'case_id': unit['case_id'],
                                 'anchor_time': unit['anchor_time'], 'days': unit_dates[unit['id']]}
                                for unit in group],
                'ORIGINAL_FIELDS': [{'case_id': case, 'date': day, 'records': originals[case, day]}
                                    for case, day in sorted(group_keys) if originals.get((case, day))],
            }
            if partial:
                payload['CHECK_ONLY_EVIDENCE_IDS'] = ids
            if check_unattributed:
                payload['ALL_CITED_EVIDENCE_IDS'] = [unit['id'] for unit in units]
            if len(json.dumps(payload, ensure_ascii=False, default=str)) > self.s.max_input_chars:
                return False
            verdict = await self.models.call('original_fact_guard', payload, OriginalFactCheck, trace)
            if verdict.unsupported or verdict.unsupported_claims:
                if verdict.unsupported_claims and all(
                    claim.strip() and claim in draft for claim in verdict.unsupported_claims
                ):
                    claims.update(verdict.unsupported_claims)
                else:
                    issues.update(ids or ['UNATTRIBUTED_CASE_FACT'])
            return True

        async def checked(group, **kwargs):
            # An oversized request must never be treated as a successful check.
            if await check(group, **kwargs):
                return
            if len(group) > 1:
                # Two citations from one patient can exceed the budget together
                # even when each citation has enough room for its complete records.
                for unit in group:
                    await checked([unit], partial=True)
                return
            ids = [unit['id'] for unit in group]
            trace.save('original_fact_guard_input_limit_'+uuid4().hex[:12], {'evidence_ids': ids})
            issues.update(ids or ['UNATTRIBUTED_CASE_FACT'])

        if not await check(present):
            groups = {}
            for unit in present:
                groups.setdefault(unit['case_id'], []).append(unit)
            await asyncio.gather(
                checked([], partial=True, check_unattributed=True),
                *(checked(group, partial=True) for group in groups.values()),
            )
        return {key: sorted(values) for key, values in
                (('evidence_ids', issues), ('claims', claims)) if values}

    async def answer(self, req):
        original_question=req.model_dump(mode='json')
        req=self.source_request(req)
        try:
            self.validate_source_scope(req)
            validated_current=current_input(req)
        except BoundaryError as exc:
            trace=self.trace(req)
            trace.save('00_original_question',original_question)
            trace.save('00_question',req)
            response=BuildResponse(request_id=req.request_id,trace_id=trace.trace_id,
                status='FAILED',reason=str(exc),mode=self.s.mode)
            output={'request_id':req.request_id,'trace_id':trace.trace_id,'experience':dump(response),
                'status':'FAILED','answer':None,'reason':str(exc),'mode':self.s.mode,'corrected':False,'case_experience_used':False,
                'analysis_scope':req.analysis_scope,'data_source':self.s.public()['source_name']}
            trace.save('answer_failure',{'type':'BoundaryError','code':str(exc)})
            trace.save('answer_response',output);trace.finish(response)
            return output
        entry=self.prepared.get(req.plan_token)
        trace=entry['trace'] if entry and entry['identity']==self.plan_identity(req) else self.trace(req)
        trace.save('00_original_question',original_question)
        trace.save('00_question',req)
        req=await self.resolve_fixed_knowledge(req,trace)
        build_req=BuildRequest.model_validate(req.model_dump(exclude={'use_case'}))
        if req.use_case:
            response=await self.build(build_req,trace)
        else:
            response=BuildResponse(request_id=req.request_id,trace_id=trace.trace_id,status='NOT_NEEDED',reason='调用方关闭病例增强',mode=self.s.mode)
            response.provenance.update(data_source=self.s.public()['source_name'],analysis_scope=req.analysis_scope)
            if self.retrospective:
                from .summary_source import LIMITATIONS
                response.provenance['limitations']=LIMITATIONS
            trace.finish(response)
        payload={**validated_current,'FIXED_KNOWLEDGE':req.fixed_knowledge}
        payload['FIXED_KNOWLEDGE_STATUS']=trace.fixed_knowledge_result['status']
        payload['FIXED_KNOWLEDGE_SOURCES']=trace.fixed_knowledge_result['sources']
        payload['FIXED_KNOWLEDGE_LIMITATIONS']=trace.fixed_knowledge_result['limitations']
        if response.status=='READY' and response.case_useful:
            payload['CASE_EXPERIENCE']=dump(response.case_experience_bundle)
        if 'CASE_EXPERIENCE' in payload:
            await self.prepare_source_hints(payload['CASE_EXPERIENCE'],trace)
        trace.save('10_final_input',payload)
        output={'request_id':req.request_id,'trace_id':trace.trace_id,'experience':dump(response),
                'status':'FAILED','answer':None,'mode':self.s.mode,'corrected':False,'case_experience_used':False,
                'analysis_scope':req.analysis_scope,'data_source':self.s.public()['source_name']}
        output['fixed_knowledge_status']=trace.fixed_knowledge_result['status']
        output['fixed_knowledge_limitations']=trace.fixed_knowledge_result['limitations']
        try:
            async with asyncio.timeout(self.s.answer_timeout_ms/1000) as answer_deadline:
                async with trace.stage('final_reasoner'):
                    draft=await self.models.call('reasoner',payload,AnswerDraft,trace,reasoner=True)
                    trace.save('11_draft_answer',draft)
                async with trace.stage('evidence_guard'):
                    guard=await self.models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace)
                    trace.save('12_guard',guard)
                bundle=payload.get('CASE_EXPERIENCE')
                missing=uncited_case_ids(draft.answer,bundle) if bundle else []
                if missing:
                    trace.save('answer_case_citation_rejections',{'case_ids':missing})
                original_issues=await self.check_original_case_facts(draft.answer,bundle,trace)
                if original_issues:
                    trace.save('answer_original_fact_rejections',original_issues)
                if not guard.passed() or missing or original_issues:
                    output['corrected']=True
                    async with trace.stage('correction'):
                        feedback=dump(guard)
                        if missing:
                            feedback.update(case_fact_unsupported=True,case_ids_missing_evidence_unit_citations=missing)
                        if original_issues:
                            feedback['case_fact_unsupported']=True
                            if 'evidence_ids' in original_issues:
                                feedback['originally_unsupported_case_evidence']=original_issues['evidence_ids']
                            if 'claims' in original_issues:
                                feedback['originally_unsupported_case_claims']=original_issues['claims']
                        draft=await self.models.call('reasoner',{**payload,'DRAFT':draft.answer,'GUARD_ERRORS':feedback},AnswerDraft,trace,reasoner=True)
                        trace.save('11_corrected_draft_answer',draft)
                        guard=await self.models.call('guard',{**payload,'DRAFT':draft.answer},Guard,trace)
                        trace.save('12_guard_after_correction',guard)
                        missing=uncited_case_ids(draft.answer,bundle) if bundle else []
                        if missing:
                            trace.save('answer_case_citation_rejections_after_correction',{'case_ids':missing})
                        original_issues=await self.check_original_case_facts(draft.answer,bundle,trace)
                        if original_issues:
                            trace.save('answer_original_fact_rejections_after_correction',original_issues)
                if bundle and (missing or original_issues or guard.case_fact_unsupported
                               or guard.case_causality_overreach or guard.case_probability_overreach
                               or guard.case_overrides_fixed_knowledge):
                    async with trace.stage('answer_without_case'):
                        fallback={key:value for key,value in payload.items() if key!='CASE_EXPERIENCE'}
                        trace.save('10_fallback_input',fallback)
                        draft=await self.models.call('reasoner',fallback,AnswerDraft,trace,reasoner=True)
                        trace.save('11_fallback_draft_answer',draft)
                        guard=await self.models.call('guard',{**fallback,'DRAFT':draft.answer},Guard,trace)
                        trace.save('12_fallback_guard',guard)
                        missing=sorted({unit['case_id'] for unit in bundle['case_evidence_units']
                            if mentions_id(draft.answer,unit['case_id']) or mentions_id(draft.answer,unit['id'])})
                        if missing:
                            trace.save('answer_fallback_case_rejections',{'case_ids':missing})
                        if not guard.passed() or missing:
                            bundle=None
                        original_issues={}
                if guard.passed() and not missing and not original_issues:
                    used=bool(bundle and any(mentions_id(draft.answer,unit['id'])
                                             for unit in bundle['case_evidence_units']))
                    if bundle and not used and not any(
                        mentions_id(draft.answer,unit['case_id']) for unit in bundle['case_evidence_units']
                    ):
                        grounded=await self.try_literal_original(draft,bundle,payload,trace,answer_deadline)
                        if grounded:
                            draft, bundle = grounded
                            output['answer_case_evidence_units'] = bundle['case_evidence_units']
                            used = True
                    output.update(status='READY',answer=draft.answer,case_experience_used=used)
                    trace.save('13_final_answer',draft)
                else:
                    output['status']='UNVERIFIED'
        except TimeoutError:
            output['status']='TIMEOUT'
        except Exception as exc:
            trace.save('answer_failure',{'type':type(exc).__name__})
        trace.save('answer_response',output)
        trace.finish(response)
        return output
