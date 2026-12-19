"""Opt-in independent answer routes and an evidence-based comparison.

Nothing here is called by the existing build/answer endpoints. Neither answer is
shown to the other generator; comparison starts only after both guarded routes
finish. The comparison is a review aid, never a new clinical gold standard.
"""
import asyncio
from time import perf_counter
from uuid import uuid4
from pydantic import Field, model_validator
from typing import Literal
from .models import Strict, BuildRequest, AnswerRequest
from .audit import Trace
from .temporal import BoundaryError


class CrossCheckRequest(BuildRequest):
    @model_validator(mode='after')
    def fresh_routes(self):
        if self.plan_token is not None:
            raise ValueError('双路径核验从同一输入独立开始，不复用预规划标识')
        return self


class Finding(Strict):
    topic: str = Field(min_length=1, max_length=300)
    direct_claim: str = Field(max_length=1500)
    enhanced_claim: str = Field(max_length=1500)
    assessment: Literal['consistent', 'case_added_hypothesis', 'conflict', 'unsupported', 'insufficient_evidence']
    explanation: str = Field(min_length=1, max_length=1800)
    source_refs: list[str] = Field(default_factory=list, max_length=20)


class Comparison(Strict):
    summary: str = Field(min_length=1, max_length=2000)
    findings: list[Finding] = Field(min_length=1, max_length=12)
    missing_information: list[str] = Field(default_factory=list, max_length=12)


def evidence_catalog(req, enhanced):
    catalog={}
    for field,value in req.current_patient_key_context.model_dump(mode='json').items():
        if value:
            catalog['CURRENT:'+field]={'kind':'current_patient','content':value}
    for i,value in enumerate(req.fixed_knowledge):
        catalog[f'KNOWLEDGE:{i}']={'kind':'fixed_knowledge','content':value}
    from .engine import mentions_id
    bundle=enhanced['experience']['case_experience_bundle']
    for unit in bundle['case_evidence_units']:
        if mentions_id(enhanced['answer'],unit['id']):
            catalog['CASE:'+unit['id']]={'kind':'historical_case','content':unit}
    return catalog


def validate_comparison(comparison, catalog, direct_answer, enhanced_answer):
    for finding in comparison.findings:
        if finding.direct_claim and finding.direct_claim not in direct_answer:
            raise BoundaryError('交叉核验歪曲了直答路线的原文')
        if finding.enhanced_claim and finding.enhanced_claim not in enhanced_answer:
            raise BoundaryError('交叉核验歪曲了病例路线的原文')
        refs=set(finding.source_refs)
        if not refs<=catalog.keys():
            raise BoundaryError('交叉核验引用不存在')
        if finding.assessment in ('consistent','case_added_hypothesis','conflict') and not refs:
            raise BoundaryError('一致、案例增量或冲突判断必须绑定输入证据')
        if finding.assessment=='case_added_hypothesis' and not any(catalog[r]['kind']=='historical_case' for r in refs):
            raise BoundaryError('病例增量判断缺少历史证据')
        if finding.assessment=='consistent' and not any(catalog[r]['kind']!='historical_case' for r in refs):
            raise BoundaryError('不能仅凭案例把两份答案判为有依据的一致')


async def cross_check(engine, req: CrossCheckRequest):
    req=engine.source_request(req)
    engine.validate_source_scope(req)
    trace=Trace(engine.s.runs_dir,req.request_id,engine.s)
    from .engine import current_input
    current_input(req)
    req=await engine.resolve_fixed_knowledge(req,trace)
    # Freeze one retrieved knowledge set for both arms, including an empty or
    # failed retrieval. Independent retries would invalidate the comparison.
    req=req.model_copy(update={'retrieve_fixed_knowledge':False})
    trace.save('00_question',req)
    trace.save('workflow',{'name':'cross_check','version':'1.0.0','opt_in':True})
    started=perf_counter()
    output={'request_id':req.request_id,'trace_id':trace.trace_id,'mode':engine.s.mode,
            'status':'FAILED','reason':'','direct':None,'enhanced':None,'comparison':None,
            'evidence_catalog':{},'requires_clinical_review':True,
            'limitations':['两条路线使用同一模型配置，输入相互隔离不等于模型错误相互独立。',
                           '两份答案及历史病例都不是金标准，一致也不证明临床正确。'],
            'timings_ms':{}}
    output.update(analysis_scope=req.analysis_scope,data_source=engine.s.public()['source_name'])
    if engine.retrospective:
        from .summary_source import LIMITATIONS
        output['limitations'].extend(LIMITATIONS)
    base=req.model_dump(exclude={'plan_token'})
    children={key:AnswerRequest(**{**base,'request_id':'CROSS_'+uuid4().hex,'use_case':key=='enhanced'})
              for key in ('direct','enhanced')}
    trace.save('route_requests',children)

    async def run_route(key):
        begin=perf_counter()
        try:
            output[key]=await engine.answer(children[key])
        except Exception as exc:
            output[key]={'request_id':children[key].request_id,'status':'FAILED','answer':None}
            trace.save(key+'_failure',{'type':type(exc).__name__})
        finally:
            output['timings_ms'][key]=round((perf_counter()-begin)*1000,3)
            if output[key] is not None:trace.save(key+'_response',output[key])

    # A case build, two concurrent guarded answers, then one bounded comparison.
    case_budget=min(req.timeout_ms or engine.s.timeout_ms,engine.s.max_timeout_ms)
    total_budget=case_budget+engine.s.recall_timeout_ms+2*engine.s.answer_timeout_ms
    try:
        async with asyncio.timeout(total_budget/1000):
            await asyncio.gather(*(run_route(key) for key in children))
            direct,enhanced=output['direct'],output['enhanced']
            if any(r.get('status')!='READY' or not r.get('answer') for r in (direct,enhanced)):
                output.update(status='PARTIAL',reason='至少一条回答路线未完成或未通过证据检查，未执行交叉核验。')
            else:
                if not enhanced.get('case_experience_used'):
                    output.update(status='SKIPPED',reason='病例路线的最终回答未采用病例经验，本次未执行交叉核验。')
                else:
                    catalog=evidence_catalog(req,enhanced)
                    from .engine import current_input
                    payload={**current_input(req),
                             'SOURCE_EVIDENCE':catalog,'DIRECT_ANSWER':direct['answer'],'ENHANCED_ANSWER':enhanced['answer']}
                    trace.save('comparison_input',payload)
                    async with asyncio.timeout(engine.s.answer_timeout_ms/1000):
                        async with trace.stage('cross_check'):
                            comparison=await engine.models.call('crosscheck',payload,Comparison,trace,reasoner=True)
                            validate_comparison(comparison,catalog,direct['answer'],enhanced['answer'])
                    output.update(status='READY',comparison=comparison.model_dump(mode='json'),evidence_catalog=catalog)
    except TimeoutError:
        output.update(status='TIMEOUT',reason='交叉核验超时，已完成的单条路线仅供分别查看。')
    except Exception as exc:
        trace.save('cross_check_failure',{'type':type(exc).__name__})
        output.update(status='PARTIAL',reason='交叉核验生成或来源校验失败，未发布核验意见；可分别查看已完成的回答。')
    finally:
        output['timings_ms'].update(trace.timings)
        output['timings_ms']['total']=round((perf_counter()-started)*1000,3)
        trace.save('cross_check_response',output)
    return output
