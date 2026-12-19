from datetime import datetime
from enum import Enum
import re
from typing import Literal
from uuid import uuid4
from pydantic import BaseModel, ConfigDict, Field, AwareDatetime, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class ContextSource(Strict):
    source_id: str = Field(min_length=1, max_length=150)
    available_time: AwareDatetime
    version: str = Field(min_length=1, max_length=150)
    time_basis: Literal['verified_availability', 'document_timestamp', 'synthetic', 'summary_snapshot']


class Context(Strict):
    patient_summary: str = Field('', max_length=6000)
    recent_course: str = Field('', max_length=6000)
    current_key_issues: list[str] = Field(default_factory=list, max_length=20)
    current_treatments: list[str] = Field(default_factory=list, max_length=20)
    organ_support: list[str] = Field(default_factory=list, max_length=20)
    source_metadata: dict[str, ContextSource] = Field(default_factory=dict, max_length=100)


class BuildRequest(Strict):
    request_id: str = Field(default_factory=lambda: 'REQ_' + uuid4().hex, pattern=r'^[A-Za-z0-9_-]{1,80}$')
    query_patient_id: str = Field(min_length=1, max_length=120)
    query_anchor_time: AwareDatetime
    doctor_question: str = Field(min_length=1, max_length=3000)
    current_patient_key_context: Context
    fixed_knowledge: list[str] = Field(default_factory=list, max_length=30)
    retrieve_fixed_knowledge: bool = True
    timeout_ms: int = Field(0, ge=0, le=3600000)
    plan_token: str | None = Field(None, pattern=r'^[a-f0-9]{32}$')
    analysis_scope: Literal['historical_document_time', 'retrospective_summary', 'strict_historical'] = 'historical_document_time'
    excluded_patient_ids: list[str] = Field(default_factory=list, max_length=100)
    experience_recall_mode: Literal['strict', 'broad'] = 'strict'

    @model_validator(mode='after')
    def bounded(self):
        if not self.doctor_question.strip():
            raise ValueError('问题不能为空')
        if any(not p or len(p)>120 for p in self.excluded_patient_ids):
            raise ValueError('排除患者 ID 不合法')
        if len(self.model_dump_json()) > 24000:
            raise ValueError('当前关键上下文与固定知识总长度超出 24000 字符')
        return self


class Goal(str, Enum):
    DIAGNOSTIC_CLUE = 'DIAGNOSTIC_CLUE'
    TRAJECTORY = 'TRAJECTORY'
    RISK_SIGNAL = 'RISK_SIGNAL'
    TREATMENT_PATH = 'TREATMENT_PATH'
    RESPONSE_PATTERN = 'RESPONSE_PATTERN'
    OUTCOME_REFERENCE = 'OUTCOME_REFERENCE'


LAB_MEASUREMENT = re.compile(r'(?<![\d.])[-−]?\d+(?:\.\d+)?\s*(?:mg/L|mg/dl|mg/dL|g/dL|g/L|ng/mL|pg/mL|U/L|mmol/L|umol/L|μmol/L|10\^?9/L|10\^?12/L|mmHg|次/分|bpm|℃|°C|%|ml|mL|L/min|U/min|μg/min|ug/min|μg/kg/min|ug/kg/min)')


class ComparisonRequirement(Strict):
    topic: str = Field(min_length=1, max_length=200)
    goals: list[Goal] = Field(min_length=1, max_length=6)
    required_topics: list[str] = Field(min_length=1, max_length=12)
    reason: str = Field(min_length=1, max_length=500)
    # primary = the condition the question itself asks about (e.g. 发热 in a fever question);
    # support = background similarity (e.g. 昏迷).  Defaults to support so a legacy plan
    # without priorities keeps working unchanged.
    priority: Literal['primary', 'support'] = 'support'


class Plan(Strict):
    need_case_experience: bool
    task_description: str
    case_goals: list[Goal]
    time_horizons: list[float] = Field(default_factory=list, max_length=8)
    focus: list[str] = Field(default_factory=list, max_length=12)
    case_utility_query: str
    comparison_requirements: list[ComparisonRequirement] = Field(default_factory=list, max_length=12)

    @model_validator(mode='after')
    def consistent(self):
        if self.need_case_experience and not self.case_goals:
            raise ValueError('启用经验必须给出增量价值目标')
        if not self.need_case_experience and self.case_goals:
            raise ValueError('不使用经验时目标必须为空')
        if any(x <= 0 for x in self.time_horizons):
            raise ValueError('观察范围必须为正小时数')
        for name in self.focus:
            if LAB_MEASUREMENT.search(name):
                raise ValueError('focus 不能写入当前患者的精确测量值，须改写成状态名称：'+name)
        if self.comparison_requirements:
            targets=[r.topic for r in self.comparison_requirements]
            if len(set(targets))!=len(targets) or set(targets)!=set(self.focus):
                raise ValueError('关键比较条件必须逐一覆盖focus，不能重复或增加其他目标')
            topics=set(self.focus)
            for rule in self.comparison_requirements:
                if any(not t.strip() or len(t)>200 for t in rule.required_topics):
                    raise ValueError('关键比较项不能为空或过长')
                if len(set(rule.required_topics))!=len(rule.required_topics):
                    raise ValueError('关键比较项不能重复')
                for topic in rule.required_topics:
                    if LAB_MEASUREMENT.search(topic):
                        raise ValueError('关键比较项不能写入当前患者的精确测量值，须改写成状态名称：'+topic)
                if not set(rule.goals)<=set(self.case_goals):
                    raise ValueError("比较目标只能使用已启用的经验类型")
                topics.update(rule.required_topics)
            if len(topics)>24:
                raise ValueError('关键比较项总数不能超过24，不能静默截断')
        return self


class SourceRef(Strict):
    source_id: str = Field(min_length=1, max_length=150)
    version: str = Field(min_length=1, max_length=150)
    record_id: str = Field(min_length=1, max_length=150)
    field: str = Field(min_length=1, max_length=100)
    quote: str = Field(min_length=1, max_length=4000)
    source_start: int | None = Field(default=None, ge=0)
    source_end: int | None = Field(default=None, ge=0)
    source_system: str = Field('', max_length=200)
    verification_status: Literal['original_record', 'summary_only', 'unverified', 'synthetic'] = 'unverified'


class Event(Strict):
    event_id: str = Field(min_length=1, max_length=150)
    occurred_at: AwareDatetime
    available_at: AwareDatetime
    recorded_at: AwareDatetime | None = None
    snapshot_at: AwareDatetime | None = None
    availability_basis: Literal['verified_availability', 'document_timestamp', 'summary_snapshot', 'unverified', 'synthetic'] = 'unverified'
    kind: Literal['observation', 'diagnosis', 'treatment', 'outcome']
    text: str = Field(min_length=1, max_length=4000)
    clinical_phase: str = Field('', max_length=120)
    time_basis: Literal['source_timestamp', 'document_timestamp', 'summary_event_date'] = 'document_timestamp'
    treatment_ref: str | None = None
    action_status: Literal['EXECUTED', 'NOT_PERFORMED', 'PLANNED', 'CANCELLED', 'STOPPED', 'CONTINUED', 'UNKNOWN'] = 'UNKNOWN'
    source_refs: list[SourceRef] = Field(min_length=1, max_length=10)


class Timeline(Strict):
    case_id: str = Field(min_length=1, max_length=150)
    patient_id: str = Field(min_length=1, max_length=150)
    dataset: Literal['clinical', 'synthetic'] = 'clinical'
    provenance_kind: Literal['original_timestamped', 'retrospective_summary']
    complete_through: AwareDatetime
    event_complete_through: AwareDatetime | None = None
    events: list[Event] = Field(min_length=1, max_length=3000)
    source_exclusions: list[dict] = Field(default_factory=list)
    raw_source_snapshot: dict = Field(default_factory=dict)

    @model_validator(mode='after')
    def valid_timeline(self):
        if len({x.event_id for x in self.events}) != len(self.events):
            raise ValueError('event_id 必须在病例内唯一')
        refs = {}
        if self.raw_source_snapshot:
            import hashlib
            import json
            snapshot_version=hashlib.sha256(json.dumps(self.raw_source_snapshot,default=str,
                sort_keys=True,ensure_ascii=False).encode()).hexdigest()
            for event in self.events:
                for ref in event.source_refs:
                    text=self.raw_source_snapshot.get(ref.field)
                    if (ref.version!=snapshot_version or ref.record_id!=str(self.raw_source_snapshot.get('id'))
                            or not isinstance(text,str) or ref.source_start is None or ref.source_end is None
                            or ref.source_end<=ref.source_start
                            or text[ref.source_start:ref.source_end]!=ref.quote):
                        raise ValueError('摘要引用与保留的源快照、版本或原文位置不一致')
        for event in self.events:
            if (self.provenance_kind=='retrospective_summary') != (event.time_basis=='summary_event_date'):
                raise ValueError('摘要事件日期与时间线来源类型不一致')
            if self.event_complete_through and event.occurred_at>self.event_complete_through:
                raise ValueError('事件晚于摘要事件截止日期')
            if max(event.occurred_at, event.available_at) > self.complete_through:
                raise ValueError('事件晚于时间线完整截止时点')
            if event.kind == 'treatment' and not event.treatment_ref:
                raise ValueError('治疗事件缺少 treatment_ref')
            for ref in event.source_refs:
                key = ref.source_id
                if key in refs and refs[key] != ref:
                    raise ValueError('同一 source_id 不能指向多个内容版本')
                refs[key] = ref
        return self


class PastCase(Strict):
    case_id: str
    patient_id: str
    anchor_time: AwareDatetime
    past_state: list[Event]
    source_refs: list[SourceRef]
    rank: int
    similarity_score: float
    snapshot_hash: str
    original_rank: int | None = None
    rerank_score: float | None = None
    # Position in the matcher service reply, before any source/identity filtering.
    # rank stays the display index after filtering; the two are deliberately separate.
    matcher_rank: int | None = None
    # 'primary_verified' | 'partial_similarity' | '' (legacy plan without priorities).
    experience_scope: str = Field(default='', max_length=40)


class Applicability(Strict):
    case_id: str
    usable: bool
    question_relevant_similarity: list[str]
    important_differences: list[str]
    fatal_mismatch: bool
    fatal_mismatch_reason: str
    topic_comparisons: list['TopicComparison'] = Field(default_factory=list, max_length=24)
    source_validation_errors: list[dict[str,str]] = Field(default_factory=list,max_length=24)
    eligible_topics: list[str] = Field(default_factory=list, max_length=12)
    topic_blocks: dict[str, list[str]] = Field(default_factory=dict, max_length=12)

    @model_validator(mode='after')
    def fatal(self):
        if self.usable and self.fatal_mismatch:
            raise ValueError('致命差异病例不得可用')
        return self


class ApplicabilityBatch(Strict):
    cases: list[Applicability] = Field(max_length=4)


class TopicComparison(Strict):
    topic: str = Field(min_length=1, max_length=200)
    relation: Literal['MATCH', 'MISMATCH', 'UNKNOWN']
    current_observation: str = Field(default='', max_length=400)
    past_event_ref: str | None = Field(default=None, max_length=150)
    past_observation: str = Field(default='', max_length=400)
    reason: str = Field(default='', max_length=250)
    # Audit of a program correction.  The model never supplies these; the airway-route
    # check writes them so the original judgment and the supporting quotes stay traceable.
    model_relation: Literal['MATCH', 'MISMATCH', 'UNKNOWN'] | None = None
    program_correction: str = Field(default='', max_length=400)
    airway_current_routes: list[str] = Field(default_factory=list, max_length=6)
    airway_past_routes: list[str] = Field(default_factory=list, max_length=6)


class GroundedApplicability(Strict):
    case_id: str
    topic_comparisons: list[TopicComparison] = Field(min_length=1, max_length=24)


class GroundedApplicabilityBatch(Strict):
    cases: list[GroundedApplicability] = Field(max_length=2)


Applicability.model_rebuild()


class Claim(Strict):
    text: str = Field(min_length=1, max_length=1000)
    event_refs: list[str] = Field(min_length=1, max_length=20)
    source_refs: list[str] = Field(min_length=1, max_length=20)
    treatment_refs: list[str] = Field(default_factory=list, max_length=20)
    comparison_topic: str = Field(default='', max_length=200)


class EvidenceSlice(Strict):
    case_id: str
    relevant_similarity: list[str]
    important_differences: list[str]
    diagnostic_clues: list[Claim] = Field(default_factory=list)
    future_trajectory: list[Claim] = Field(default_factory=list)
    risk_signals: list[Claim] = Field(default_factory=list)
    treatment_path: list[Claim] = Field(default_factory=list)
    response_pattern: list[Claim] = Field(default_factory=list)
    outcome_reference: list[Claim] = Field(default_factory=list)
    limitations: list[str]
    event_refs: list[str]
    treatment_refs: list[str]
    source_refs: list[str]


class EvidenceSliceOutput(EvidenceSlice):
    limitations: list[str] = Field(max_length=12)


class SliceBatch(Strict):
    cases: list[EvidenceSliceOutput] = Field(max_length=4)


class DecisionPoint(Strict):
    id: str
    question: str


class DecisionPoints(Strict):
    points: list[DecisionPoint] = Field(max_length=20)


class EpisodeDraft(Strict):
    case_id: str
    comparison_topic: str = Field(default='', max_length=200)
    decision_point_id: str
    comparable: bool
    state_at_anchor: str
    action_category: Literal['INITIATE', 'ESCALATE', 'DEESCALATE', 'CONTINUE', 'STOP', 'DEFER_OR_NONE', 'OTHER']
    action: str
    action_event_ref: str | None
    non_action_event_ref: str | None = None
    decision_documented: bool
    documented_reason: str
    co_intervention_refs: list[str]
    next_major_action_ref: str | None
    source_refs: list[str]


class EpisodeBatch(Strict):
    episodes: list[EpisodeDraft] = Field(max_length=12)


class DecisionEpisodeRecord(Strict):
    case_id: str
    decision_point_id: str
    comparison_topic: str
    comparable: bool
    comparability_note: str = ''
    record_status: Literal['DOCUMENTED_ACTION','DOCUMENTED_DEFERRED','NO_ACTION_RECORDED',
                           'NOT_PERFORMED','PLANNED','CANCELLED']
    action: str
    documented_reason: str
    action_event_ref: str | None
    non_action_event_ref: str | None
    decision_time: AwareDatetime | None
    source_refs: list[SourceRef]
    hour_windows: dict[str, dict]
    complete_through: AwareDatetime


class Pattern(Strict):
    text: str = Field(min_length=1, max_length=1200)
    case_ids: list[str] = Field(min_length=1, max_length=12)
    evidence_refs: list[str] = Field(min_length=1, max_length=40)
    comparison_topic: str = Field(default='', max_length=200)


class ContrastivePattern(Strict):
    comparison_topic: str = Field(default='', max_length=200)
    branch_a: str
    branch_b: str
    branch_a_case_ids: list[str] = Field(min_length=1)
    branch_b_case_ids: list[str] = Field(min_length=1)
    shared_pre_anchor_features: list[str]
    different_pre_anchor_features: list[str]
    possible_discriminators: list[str]
    pre_anchor_event_refs: list[str] = Field(min_length=1)
    branch_evidence_refs: list[str] = Field(min_length=1)


class Bundle(Strict):
    case_useful: bool
    limitations: list[str] = Field(default_factory=list)
    diagnostic_patterns: list[Pattern] = Field(default_factory=list)
    trajectory_branches: list[Pattern] = Field(default_factory=list)
    risk_patterns: list[Pattern] = Field(default_factory=list)
    treatment_paths: list[Pattern] = Field(default_factory=list)
    response_patterns: list[Pattern] = Field(default_factory=list)
    outcome_patterns: list[Pattern] = Field(default_factory=list)
    contrastive_patterns: list[ContrastivePattern] = Field(default_factory=list)
    current_patient_alignment: list[str] = Field(default_factory=list)
    important_differences: list[str] = Field(default_factory=list)
    missing_discriminating_information: list[str] = Field(default_factory=list)
    case_evidence_units: list[dict] = Field(default_factory=list)


class Guard(Strict):
    patient_fact_unsupported: bool
    case_fact_unsupported: bool
    case_causality_overreach: bool
    case_probability_overreach: bool
    case_overrides_fixed_knowledge: bool

    def passed(self):
        return not any(self.model_dump().values())


class OriginalFactCheck(Strict):
    unsupported: bool
    unsupported_claims: list[str] = Field(default_factory=list, max_length=50)


class AnswerDraft(Strict):
    answer: str = Field(min_length=1, max_length=18000)


class LiteralSentence(Strict):
    """Pick one verbatim original sentence that supports a cited observation."""
    unit_id: str = Field(min_length=1, max_length=200)
    sentence: str = Field(default='', max_length=220)
    reason: str = Field(default='', max_length=300)


class BuildResponse(Strict):
    request_id: str
    trace_id: str
    diagnostics: dict = Field(default_factory=dict)
    status: Literal['READY', 'NOT_NEEDED', 'NO_USABLE_CASE', 'TIMEOUT', 'FAILED']
    case_useful: bool = False
    reason: str = ''
    case_experience_bundle: Bundle | None = None
    decision_points: list[DecisionPoint] = Field(default_factory=list,max_length=20)
    decision_episodes: list[DecisionEpisodeRecord] = Field(default_factory=list,max_length=240)
    provenance: dict = Field(default_factory=dict)
    timings_ms: dict[str, float] = Field(default_factory=dict)
    mode: Literal['live', 'demo']


class AnswerRequest(BuildRequest):
    use_case: bool = True


class PlanResponse(Strict):
    request_id: str
    trace_id: str
    status: Literal['PLANNED', 'NOT_NEEDED', 'TIMEOUT', 'FAILED']
    plan_token: str | None = None
    plan: Plan | None = None
    mode: Literal['live', 'demo']
