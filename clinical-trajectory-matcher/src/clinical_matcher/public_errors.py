"""Public exception diagnostics must never contain raw model or patient input."""
from collections import Counter
import re
from typing import get_args

import pymysql
from pydantic import ValidationError
from pydantic_core import ErrorType
from .providers import ProviderError

# Approved static application messages only; never allow appended field values.
PUBLIC_STATIC_ERRORS = frozenset({
    '模型调用审计保存失败',
    'clinical_input_changed',
    'configuration_or_validation_changed',
    'fact_semantics_changed',
    'no_valid_facts',
    'parent_binding_failed',
    'quote_binding_failed',
    'vector_document_changed',
    '临床数值必须为有限数',
    '临时查询包含截止时点之后的文书',
    '临时查询文本超过 20000 字符',
    '临时查询没有抽取到可比较的临床问题',
    '临时查询的事实抽取失败；不能解释为没有相似病例',
    '事实名称不能定位到引用',
    '事实引用不在本次输入片段中',
    '事实日期与已校验事件片段不一致',
    '事实缺少有效原文引用',
    '事实部位不能定位到引用',
    '仅有极值范围不能推断变化方向',
    '仅补建向量时必须指定病例',
    '侧别缺少原文依据',
    '候选不属于本次结果',
    '候选病例尚无可用事实，请先构建或重试失败记录；本次不能判断为无相似病例',
    '匹配事实父摘要的身份或版本不一致',
    '匹配事实的父摘要版本不存在',
    '匹配结果不存在',
    '同一服务返回的向量维度不一致，需要重建索引',
    '同一来源记录 ID 存在不同内容，导入已取消',
    '向量数量与事实文档数量不一致',
    '向量格式异常',
    '向量维度或数值异常',
    '嵌入响应数量不一致',
    '嵌入响应索引异常',
    '已有候选被评价为可接受，请先修改该候选的评价',
    '当前事实指向归档日之后的事件',
    '循迹的候选病例尚无可用事实；请在循迹中完成构建',
    '必须明确重排分数标度',
    '患者摘要日期段重复或逆序，未自动合并',
    '患者摘要缺少 YYYY-MM-DD： 日期段，未将整篇摘要当作一天导入',
    '所选临床问题不在查询截止范围内',
    '抽取响应缺少 facts 数组',
    '排除患者 ID 不合法',
    '摘要段落缺少来源、版本或真实快照时间',
    '摘要没有可用的带日期事件',
    '摘要生成状态不是成功，未导入匹配库',
    '数据库标识符只能含字母、数字和下划线',
    '整次查询评价不应指定候选',
    '文书缺少可获知时间',
    '旧事实对应的来源版本缺失，不能用于召回',
    '时间表达不在输入中',
    '未知首次可获知时间不得填入 available_at',
    '未知首次可获知时间的资料仅可用于回顾性分析',
    '本地 MySQL 状态库未配置',
    '本批病例超过行数限制，请减少患者数量；未导入不完整病程',
    '本机 Qdrant 正被其他进程使用；请通过正在运行的页面构建，或先停止另一个服务再运行命令行构建。',
    '来源片段编号不合法',
    '查询中没有可比较的临床问题；请检查事实抽取和截止日期',
    '查询文书 ID 重复',
    '查询病例尚未完成事实构建，请先构建索引',
    '查询病例或截止范围没有记录',
    '模型对话响应结构异常',
    '模型输出必须是 JSON 对象',
    '模型输出被截断',
    '模型返回的 JSON 无法解析',
    '模型返回空内容',
    '没有需要构建的病例，请先导入数据',
    '病症名称为空',
    '病程日期标题格式不合法',
    '病程日期段晚于摘要截止日',
    '经验召回目前要求单一版本的日期化 ICU 摘要',
    '规范部位缺少原文部位',
    '计划或条件性治疗不能标为已执行',
    '证据修复响应缺少 facts 数组',
    '证据复核引用了不存在或未提供的事实',
    '证据复核没有返回有效决定',
    '证据复核的匹配引用格式异常',
    '证据复核缺少支持引用',
    '证据跨越不同源文片段，无法回溯',
    '输入没有临床文本',
    '返回零向量或无效向量',
    '部位与病症没有同一语句中的关系证据',
    '重排分数不是有限数值',
    '重排分数格式异常',
    '重排分数超出配置的 0—1 标度',
    '重排结果索引缺失',
    '重排结果索引重复或越界',
    '重排返回数量与候选数量不一致',
    '问题重点必须为 1..200 字符',
    '非摘要资料不得冒用摘要快照时间',
})

_PROVIDER_PATTERN=re.compile(
    r'(?:extract|repair|normalize|verify|embedding|reranker) (?:API 尚未配置|接口 HTTP [1-5][0-9]{2}|'
    r'接口要求校园网/VPN访问（HTTP 420）；请连接后重试|接口响应格式异常|接口超时或连接失败|接口返回非 JSON)')
_VALIDATION_TYPES=frozenset(get_args(ErrorType))
_DATABASE_PATTERN=re.compile(r'源数据库操作失败（(?:unknown|[0-9]{1,5})），请检查新项目的连接与表名配置')
_VALIDATION_MESSAGE='数据或模型输出未通过结构校验（ValidationError），请核对输入和模型结构'
_PUBLIC_ERROR_TYPES=frozenset({'ValidationError','ValueError','ProviderError','TypeError','RuntimeError',
    'KeyError','AssertionError','TimeoutError','ReadTimeout','ConnectTimeout','ConnectError',
    'HTTPStatusError','OperationalError','IntegrityError','ProgrammingError','DataError',
    'DatabaseError','InterfaceError','InternalError','NotSupportedError','CancelledError','Exception'})


def safe_error(exc):
    if isinstance(exc,ValidationError):
        return _VALIDATION_MESSAGE
    if isinstance(exc,(ProviderError,ValueError)):
        message=str(exc)
        if message in PUBLIC_STATIC_ERRORS or (isinstance(exc,ProviderError) and _PROVIDER_PATTERN.fullmatch(message)):
            return message
    if isinstance(exc,pymysql.MySQLError):
        code=exc.args[0] if exc.args and isinstance(exc.args[0],int) else 'unknown'
        return f'源数据库操作失败（{code}），请检查新项目的连接与表名配置'
    return f'任务未完成（{type(exc).__name__}），请核对服务或输入'


def error_details(exc):
    name=type(exc).__name__
    result={'type':name if name in _PUBLIC_ERROR_TYPES else 'Exception'}
    if isinstance(exc,ValidationError):
        # Locations, messages, values, context and URLs may contain input data.
        errors=exc.errors(include_input=False,include_context=False,include_url=False)
        result['validation_types']=dict(Counter(
            e['type'] if e['type'] in _VALIDATION_TYPES else 'custom_validation_error' for e in errors))
    if isinstance(exc,pymysql.MySQLError) and exc.args and isinstance(exc.args[0],int):
        result['database_error_code']=exc.args[0]
    return result


def public_job(job):
    """Filter historical failure diagnostics on read without rewriting originals."""
    if job.get('status') not in {'failed','interrupted'}:return job
    result=dict(job);payload=job.get('payload')
    raw=payload.get('error',{}) if isinstance(payload,dict) else {}
    raw=raw if isinstance(raw,dict) else {}
    raw_name=raw.get('type')
    name=raw_name if isinstance(raw_name,str) and raw_name in _PUBLIC_ERROR_TYPES else 'Exception'
    detail={'type':name}
    codes=raw.get('validation_types')
    if isinstance(codes,dict):
        detail['validation_types']={key:value for key,value in codes.items()
            if key in _VALIDATION_TYPES|{'custom_validation_error'} and type(value) is int and 0<value<=100000}
    if type(raw.get('database_error_code')) is int:detail['database_error_code']=raw['database_error_code']
    message=job.get('message','')
    if not isinstance(message,str):message=''
    approved=(message in PUBLIC_STATIC_ERRORS or message==_VALIDATION_MESSAGE
              or _PROVIDER_PATTERN.fullmatch(message)
              or _DATABASE_PATTERN.fullmatch(message)
              or message in {'任务中断，可重新运行','服务重启，任务未完成；可重新运行并复用已保存进度'})
    result['message']=message if approved else (
        _VALIDATION_MESSAGE if name=='ValidationError' else f'任务未完成（{name}），请核对服务或输入')
    if 'payload' in job:result['payload']={'error':detail}
    return result
