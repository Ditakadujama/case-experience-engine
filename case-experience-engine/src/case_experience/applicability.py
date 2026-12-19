"""Source-bound per-topic comparability; missing evidence is never a negative."""
from collections import Counter
import re
from typing import Literal
from pydantic import Field, field_validator
from .models import Applicability, TopicComparison, Strict, GroundedApplicability
from .matcher_retriever import query_documents
from .temporal import BoundaryError
from .state_guard import guard_state_match

PRESSOR_TOPIC=re.compile(r'升压|血管活性|去甲')
PRESSOR_EVIDENCE=re.compile(r'升压|血管活性|去甲|肾上腺素|多巴胺|加压素|间羟胺')

# Airway route and ventilation mode are different clinical facts.  A sentence that only
# names a mode ("SPN-CPAP 通气", "机械通气") never establishes which route the patient has,
# so an airway topic may only be MATCH/MISMATCH from explicit routes implemented at the
# comparison time on both sides.  Mode words are deliberately absent from ROUTE_TOKENS:
# treating them as routes is the defect this check exists to stop.
AIRWAY_TOPIC=re.compile(r'气道|气管|插管|气切|气管造口|通气|呼吸支持|氧疗|CPAP|BiPAP|SIMV|PSV',re.I)
ROUTE_TOKENS=(('tracheostomy',re.compile(r'气管切开|气切|气管造口|经气管套管|气管套管')),
              ('orotracheal',re.compile(r'经口气管插管|经口插管|经口气管导管')),
              ('nasotracheal',re.compile(r'经鼻气管插管|经鼻插管')),
              ('endotracheal',re.compile(r'气管内插管|气管插管|气管导管')),
              ('noninvasive',re.compile(r'无创通气|无创呼吸机|经鼻高流量|高流量鼻导管|鼻导管吸氧|面罩吸氧')))
ROUTE_PLANNED=re.compile(r'(拟|计划|准备|待|择期|考虑行|需要行|拟行|即将)[^。；，,]{0,4}$')
ROUTE_REMOVED=re.compile(r'^\s*(?:[^。；，,]{0,2}(?:已)?(?:拔除|拔管|拔掉|脱机|停用|改为|更换为))')
# Removal wording also precedes the route noun ("已拔除气管导管"); checking only the
# text after the token read that sentence as an implemented endotracheal tube.
# "改为/更换为" belongs to the removed route side only when it follows the route noun
# ("气管切开改为经口插管"): before a route it introduces the route that is now in place
# ("今日改为经口气管插管"), so treating it as a removal dropped the new route and made
# the whole comparison UNKNOWN.
ROUTE_REMOVED_BEFORE=re.compile(r'(?:拔除|拔管|拔掉|脱机|停用)[^。；，,]{0,4}$')
# "未拔除气管插管" negates the removal, so the tube is still in place; it is not a removal.
ROUTE_KEPT=re.compile(r'未(?:曾)?(?:拔除|拔管|拔掉|脱机)$')
# A negated, refused or merely possible route is a mention, not an implemented route.
ROUTE_NEGATED=re.compile(r'(?:未行|未予|未做|未进行|未接受|未使用|未建立|未插|未切|未置|'
                         r'暂未|暂不|不需|不必|无需|否认|没有|未见|未再|未)[^。；，,]{0,4}$')
# A generic "气管插管" does not say oral or nasal; it only conflicts with routes it excludes.
ROUTE_GENERIC={'endotracheal':{'orotracheal','nasotracheal'}}
ROUTE_LABEL={'tracheostomy':'气管切开','orotracheal':'经口插管','nasotracheal':'经鼻插管',
             'endotracheal':'气管插管（未注明经口或经鼻）','noninvasive':'无创通气'}
ROUTE_NOT_IMPLEMENTED='未实施'


def airway_routes(text):
    """Return the routes a quote says are implemented now, and the ones it rules out.

    A mention introduced by a planning word (拟行/计划/准备), negated (未行/无需/否认) or
    closed by a removal word after the noun (已拔除/脱机/改为/更换为) is recorded
    separately: it says nothing about the current route.  A "改为/更换为" before the noun
    introduces the route now in place, so it stays implemented.  More specific tokens claim
    their span first, so “经口气管插管” is not also read as the unqualified “气管插管”.
    """
    text=text or ''
    implemented=set();excluded={};claimed=[]
    for name,pattern in ROUTE_TOKENS:
        for match in pattern.finditer(text):
            if any(match.start()<end and start<match.end() for start,end,_ in claimed):
                continue
            claimed.append((match.start(),match.end(),name))
            before=text[max(0,match.start()-12):match.start()]
            after=text[match.end():match.end()+8]
            if ROUTE_KEPT.search(before):
                implemented.add(name)
                continue
            if ROUTE_NEGATED.search(before):
                excluded[name]=excluded.get(name) or '否定提及'
                continue
            if ROUTE_PLANNED.search(before):
                excluded[name]=excluded.get(name) or '仅拟行'
                continue
            if ROUTE_REMOVED_BEFORE.search(before) or ROUTE_REMOVED.search(after):
                excluded[name]=excluded.get(name) or '已拔除或已更换'
                continue
            implemented.add(name)
    return implemented,excluded


def route_compatible(left,right):
    """Two explicit routes may describe the same airway at different wording levels."""
    return (left==right or right in ROUTE_GENERIC.get(left,())
            or left in ROUTE_GENERIC.get(right,()))


def airway_correction(topic,current,historical):
    """Deterministic airway-route judgment, or None when the topic is not an airway item.

    Returns (relation, note, current_routes, past_routes) where relation is MATCH when both
    sides state the same implemented route, MISMATCH when both state explicitly different
    routes, and UNKNOWN whenever either side has no explicit implemented route or the two
    sides differ only by a generic name that does not exclude the specific one.
    """
    if not AIRWAY_TOPIC.search(topic or ''):
        return None
    now,now_dropped=airway_routes(current)
    then,then_dropped=airway_routes(historical)
    def described(routes,dropped):
        if routes:
            return '、'.join(ROUTE_LABEL[name] for name in sorted(routes))
        if dropped:
            return '仅见'+'、'.join(f'{ROUTE_LABEL[name]}（{reason}）' for name,reason in sorted(dropped.items()))
        return '未提及气道途径'
    note=f'气道途径：当前“{described(now,now_dropped)}”；历史“{described(then,then_dropped)}”。'
    if not now or not then:
        return 'UNKNOWN',note+'任一侧未明确当前实际气道途径，仅模式描述不构成途径证据；不得据此匹配或判为相反。',now,then
    if now==then:
        return 'MATCH',note+'两侧明确途径相同。',now,then
    if all(route_compatible(left,right) for left in now for right in then):
        return ('UNKNOWN',
                note+'两侧途径措辞层级不同（泛称未注明经口或经鼻），不足以证明不同；保留未知。',now,then)
    return 'MISMATCH',note+'两侧明确途径不同。',now,then


class SourceTopicSelection(Strict):
    topic: str = Field(min_length=1,max_length=200)
    relation: Literal['MATCH','MISMATCH','UNKNOWN']
    current_observation_ref: str | None = Field(default=None,max_length=40)
    past_observation_ref: str | None = Field(default=None,max_length=40)
    reason: str = Field(default='',max_length=250)

    @field_validator('reason', mode='before')
    @classmethod
    def limit_reason(cls, value):
        # Only shorten commentary. Evidence references and judgments stay strict.
        if isinstance(value, str) and len(value) > 250:
            return value[:249] + '…'
        return value


class SourceCaseSelection(Strict):
    case_id: str
    topic_comparisons: list[SourceTopicSelection] = Field(min_length=1,max_length=24)


class SourceApplicabilityBatch(Strict):
    cases: list[SourceCaseSelection] = Field(max_length=2)


def source_fragments(text, limit=400):
    """Exact source substrings, not generated findings or inferred states."""
    for match in re.finditer(r'[^。；\n]+[。；]?',text):
        value=match.group().strip()
        for start in range(0,len(value),limit):
            part=value[start:start+limit]
            if len(part.strip())>=2:yield part


def current_observation_book(request):
    book={}
    documents=sorted(query_documents(request),key=lambda d:(d['document_time'],d['document_id']),reverse=True)
    for document in documents:
        for text in source_fragments(document['text']):
            ref=f'Q{len(book):03d}'
            book[ref]={'ref':ref,'document_id':document['document_id'],
                'document_time':document['document_time'],'text':text}
    return book


def past_observation_book(payload):
    book={}
    for event in reversed(payload['past_state']):
        if event['relative_hours']>0:raise BoundaryError('可比性片段包含 Anchor 后事件')
        for text in source_fragments(event['text']):
            if not any(text in ref['quote'] for ref in event['source_refs']):continue
            ref=f'H{len(book):03d}'
            book[ref]={'ref':ref,'event_id':event['event_id'],
                'occurred_at':event['occurred_at'],'text':text}
    return book


def bind_source_selections(item,request,past_payload,topics,current_book,past_book):
    """Reject a bad project's proof without dropping other supported projects."""
    rows=[];errors=[];seen=set()
    topic_counts=Counter(selection.topic for selection in item.topic_comparisons)
    for selection in item.topic_comparisons:
        if selection.topic not in topics:
            raise BoundaryError('可比性项目不在给定范围')
        if selection.topic in seen:
            continue
        seen.add(selection.topic)
        if topic_counts[selection.topic]>1:
            errors.append({'topic':selection.topic,'error':'可比性项目重复，待重新核验'})
            rows.append(TopicComparison(topic=selection.topic,relation='UNKNOWN'))
            continue
        current=current_book.get(selection.current_observation_ref)
        past=past_book.get(selection.past_observation_ref)
        row=TopicComparison(topic=selection.topic,relation=selection.relation,
            current_observation=current['text'] if current else '',
            past_observation=past['text'] if past else '',past_event_ref=past['event_id'] if past else None,
            reason=selection.reason)
        try:
            if selection.current_observation_ref is not None and current is None:
                raise BoundaryError('当前原文编号不存在')
            if selection.past_observation_ref is not None and past is None:
                raise BoundaryError('历史原文编号不存在或不属于该病例')
            validate_comparison(GroundedApplicability(case_id=item.case_id,topic_comparisons=[row]),
                request,past_payload,[selection.topic])
        except BoundaryError as exc:
            errors.append({'topic':selection.topic,'error':str(exc)})
            # Evidence failure only removes this topic. It never grants a match.
            row=TopicComparison(topic=selection.topic,relation='UNKNOWN',reason='引用未通过来源核验，不作为经验依据。')
        rows.append(row)
    result=validate_comparison(GroundedApplicability(case_id=item.case_id,topic_comparisons=rows),
        request,past_payload,topics)
    return result,errors


def comparison_topics(plan):
    return list(dict.fromkeys([*plan.focus,
        *(topic for rule in plan.comparison_requirements for topic in rule.required_topics)])) or [plan.task_description[:200]]


def enforce_requirements(result, plan):
    """Authorize target topics only after all prerequisite source judgments pass.

    Preserve raw MATCH/MISMATCH/UNKNOWN: eligibility is a separate decision.
    A missing plan (including a legacy cached plan) grants no implicit permission.
    Inherit dependencies only within the target’s authorized experience types.
    Reciprocal requirements form a finite set of
    source judgments, rather than an additional reason to reject a match.
    """
    relations={row.topic:row.relation for row in result.topic_comparisons}
    rules={rule.topic:rule for rule in plan.comparison_requirements}
    blocks={}; eligible=[]; fatal_targets=[]
    for target in dict.fromkeys(plan.focus):
        required={target}; visiting=set(); visited=set(); errors=[]
        target_rule=rules.get(target)
        target_goals=set(target_rule.goals) if target_rule else set()
        def collect(topic):
            if topic in visiting:
                return
            if topic in visited:return
            visiting.add(topic)
            rule=rules.get(topic)
            if rule is None and topic in plan.focus:
                errors.append('缺少该项目的关键比较条件：'+topic)
            if rule and target_goals.intersection(rule.goals):
                for dependency in rule.required_topics:
                    required.add(dependency)
                    if dependency!=topic:collect(dependency)
            visiting.remove(topic);visited.add(topic)
        collect(target)
        for topic in sorted(required):
            relation=relations.get(topic,'UNKNOWN')
            if relation!='MATCH':errors.append(topic+'：'+relation)
        if errors:
            blocks[target]=list(dict.fromkeys(errors))
            if any(relations.get(topic)=='MISMATCH' for topic in required):fatal_targets.append(target)
        else:eligible.append(target)
    result.eligible_topics=eligible
    result.topic_blocks=blocks
    result.usable=bool(eligible)
    result.fatal_mismatch=not eligible and bool(fatal_targets)
    result.fatal_mismatch_reason='；'.join(topic+'：'+', '.join(reasons) for topic,reasons in blocks.items()) if not eligible else ''
    result.question_relevant_similarity=[text for text in result.question_relevant_similarity
        if any(text.startswith(topic+'：') for topic in eligible)]
    result.important_differences.extend(topic+'不可用于经验：'+', '.join(reasons) for topic,reasons in blocks.items())
    return result


def validate_comparison(item, request, past_payload, topics):
    context=request.current_patient_key_context
    current_documents=[context.patient_summary,context.recent_course,
        *context.current_key_issues,*context.current_treatments,*context.organ_support]
    events={e['event_id']:e for e in past_payload['past_state']}
    seen=set()
    for comparison in item.topic_comparisons:
        if comparison.topic not in topics or comparison.topic in seen:
            raise BoundaryError('可比性项目不存在或重复')
        seen.add(comparison.topic)
        current=comparison.current_observation
        historical=comparison.past_observation
        if (current and len(current.strip())<2) or (historical and len(historical.strip())<2):
            raise BoundaryError('状态引用不能为空白或单个字符')
        if current and not any(current in doc for doc in current_documents):
            raise BoundaryError('当前状态必须逐字引用可见患者资料，不能把未记录补成未使用')
        if historical:
            event=events.get(comparison.past_event_ref)
            if not event or event['relative_hours']>0 or historical not in event['text'] or not any(historical in r['quote'] for r in event['source_refs']):
                raise BoundaryError('历史状态引用不存在、跨病例或不在 Anchor 前证据中')
        elif comparison.past_event_ref is not None:
            raise BoundaryError('历史事件引用缺少对应原文')
        if comparison.relation!='UNKNOWN' and (not current or not historical):
            raise BoundaryError('没有两侧明确原文，不能判定可比或相反，必须为 UNKNOWN')
        if comparison.relation!='UNKNOWN' and PRESSOR_TOPIC.search(comparison.topic):
            if not PRESSOR_EVIDENCE.search(current) or not PRESSOR_EVIDENCE.search(historical):
                raise BoundaryError('升压药项目必须引用明确药物/升压支持状态，正常血压不能证明使用或未使用')
        airway=airway_correction(comparison.topic,current,historical)
        if airway is not None:
            relation,note,now_routes,then_routes=airway
            comparison.airway_current_routes=sorted(now_routes)
            comparison.airway_past_routes=sorted(then_routes)
            if comparison.model_relation is None:
                comparison.model_relation=comparison.relation
            # Route evidence may only remove comparability.  It never upgrades an UNKNOWN
            # to MATCH, because the topic can also carry non-route content (mode, support).
            changed=relation in ('UNKNOWN','MISMATCH') and comparison.relation in ('MATCH','MISMATCH','UNKNOWN') and comparison.relation!=relation
            if changed:
                comparison.program_correction=(f'原判断{comparison.relation}改为{relation}：'+note)[:400]
                comparison.relation=relation
                comparison.reason=note[:250]
            elif comparison.relation!='UNKNOWN' and note not in comparison.reason:
                comparison.reason=(comparison.reason+' '+note).strip()[:250]
        guard_state_match(comparison)
        if comparison.relation=='UNKNOWN' and not comparison.program_correction:
            comparison.reason='可比依据不足或信息未知；未记录不代表未使用、阴性或正常。'
    for topic in topics:
        if topic not in seen:
            item.topic_comparisons.append(TopicComparison(topic=topic,relation='UNKNOWN',reason='本轮未核验该项目；不作为经验依据。'))
    matched=[c for c in item.topic_comparisons if c.relation=='MATCH']
    mismatched=[c for c in item.topic_comparisons if c.relation=='MISMATCH']
    unknown=[c for c in item.topic_comparisons if c.relation=='UNKNOWN']
    return Applicability(case_id=item.case_id,usable=bool(matched),
        question_relevant_similarity=[f'{c.topic}：当前“{c.current_observation}”；历史“{c.past_observation}”。{c.reason}' for c in matched],
        important_differences=[f'{c.topic}：当前“{c.current_observation}”；历史“{c.past_observation}”。{c.reason}' for c in mismatched]+
            [f'{c.topic}：信息未知，不能类比。' for c in unknown],
        fatal_mismatch=not matched and bool(mismatched),
        fatal_mismatch_reason='；'.join(f'{c.topic}：{c.reason}' for c in mismatched) if not matched else '',
        topic_comparisons=item.topic_comparisons)
