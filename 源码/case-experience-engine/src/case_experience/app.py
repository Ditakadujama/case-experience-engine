from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
import asyncio
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from .config import Settings
from .summary_index import create_index
from .adapters import RawTimelineClient, LocalTimelineClient, MatcherClient
from .provider import Models
from .engine import Engine
from .temporal import BoundaryError
from .models import BuildRequest, BuildResponse, AnswerRequest, PlanResponse
from .audit import metrics, latest_successful as read_latest_successful, latest_saved_result
from .cross_check import CrossCheckRequest, cross_check


def create_app(settings=None, models=None, timeline_client=None):
    s=settings or Settings.load()
    # Live recall belongs to the matcher. Only synthetic demo data has a local index.
    index=create_index(s) if s.mode=='demo' else None
    http=httpx.AsyncClient(timeout=s.http_timeout_seconds,trust_env=False,follow_redirects=False)
    matcher=MatcherClient(s,http)
    if s.mode=='demo':
        from .demo import DemoModels,demo_timelines
        if not index.stats():
            for timeline in demo_timelines():index.ingest(timeline)
        else:
            # Rebuild old synthetic snapshots after the Event time-basis field was added.
            with index.connect() as db:
                old=db.execute("SELECT DISTINCT case_id FROM slices WHERE dataset='synthetic' AND payload NOT LIKE '%\"time_basis\"%'").fetchall()
            for (case_id,) in old:index.ingest(index.timeline(case_id))
        models=models or DemoModels()
        timeline_client=timeline_client or LocalTimelineClient(index)
    engine=Engine(s,index,timeline_client or RawTimelineClient(s,http),models or Models(s,http))
    if s.mode=='live' and s.fixed_knowledge_url:
        from .fixed_knowledge import FixedKnowledgeClient
        engine.fixed_retriever=FixedKnowledgeClient(s,http)
    gateway=None
    summary=None
    if s.mode=='live' and s.source_kind=='icu_summary':
        from .summary_source import SummarySource
        summary=SummarySource(s)
        engine.raw=timeline_client or summary
    if s.mode=='live' and s.source_kind=='original' and s.transport=='ssh':
        from .ssh_transport import SSHGateway
        gateway=SSHGateway(s)
        engine.raw=timeline_client or gateway
    if s.mode=='live':
        from .matcher_retriever import MatcherRetriever
        engine.retriever=MatcherRetriever(s,matcher,engine.raw)

    @asynccontextmanager
    async def lifespan(app):
        yield
        await http.aclose()
        if gateway:gateway.close()

    app=FastAPI(title='病例经验服务',version='0.1.0',lifespan=lifespan,
                description='独立服务。READY 才可使用；其余状态继续现有问答。演示模式仅含合成数据。')
    app.state.engine=engine;app.state.index=index

    @app.middleware('http')
    async def protection(request: Request,call_next):
        if request.method not in ('GET','HEAD','OPTIONS'):
            origin=request.headers.get('origin')
            if origin and origin!=str(request.base_url).rstrip('/'):
                return JSONResponse({'detail':'不允许跨站写入'},status_code=403)
        # Limit bytes before JSON parsing, including chunked requests.
        if request.method=='POST':
            body=bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body)>131072:return JSONResponse({'detail':'请求过大'},status_code=413)
            request._body=bytes(body)
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
        return response

    @app.get('/healthz')
    async def health():
        config=s.public()
        return {'ok':True,'mode':s.mode,**{k:config[k] for k in ('source_kind','source_name','analysis_scope')}}

    @app.get('/case-experience/v1/status')
    async def status():
        shared=None
        if s.mode=='live':
            try:shared=await matcher.status()
            except Exception:shared={'available':False,'reason':'循迹服务暂不可用'}
        return {'configuration':s.public(),'index':index.stats() if index else None,
                'matcher_recall':'enabled' if s.mode=='live' else 'demo',
                'retrieval_backend':'matcher' if s.mode=='live' else 'demo_index','matcher':shared}

    @app.get('/case-experience/v1/source/profile')
    async def source_profile():
        if not summary:raise HTTPException(404,'当前未配置摘要源')
        try:return {**await asyncio.to_thread(summary.profile),'index':None,'retrieval_backend':'matcher'}
        except Exception:raise HTTPException(502,'摘要库暂不可用')

    @app.get('/case-experience/v1/patients')
    async def patients():
        if index:return {'patient_ids':index.patients('synthetic')}
        try:
            rows=await asyncio.to_thread(summary.catalog) if summary else await matcher.catalog()
            return {'patient_ids':sorted({row['patient_id'] for row in rows})}
        except Exception:raise HTTPException(502,'患者列表暂不可用')

    @app.post('/case-experience/v1/build',response_model=BuildResponse)
    async def build(req:BuildRequest):
        return await engine.build(req)

    @app.post('/case-experience/v1/plan',response_model=PlanResponse)
    async def plan(req:BuildRequest):
        return await engine.prepare(req)

    @app.post('/case-experience/v1/answer')
    async def answer(req:AnswerRequest):
        return await engine.answer(req)

    @app.post('/case-experience/v1/cross-check')
    async def compare_answers(req:CrossCheckRequest):
        try:
            return await cross_check(engine,req)
        except BoundaryError as exc:
            raise HTTPException(422,str(exc)) from exc

    @app.get('/case-experience/v1/results/latest-successful')
    async def latest_successful(patient_id:str|None=None):
        source_name=s.public()['source_name'] if s.source_kind=='icu_summary' else None
        result=await asyncio.to_thread(read_latest_successful,s.runs_dir,s.mode,source_name,patient_id)
        if result is not None:return result
        raise HTTPException(404,'当前模式和患者尚无保存的成功增强问答结果')

    @app.get('/case-experience/v1/metrics')
    async def performance():
        return await asyncio.to_thread(metrics,s.runs_dir)

    @app.get('/case-experience/v1/results/latest')
    async def saved_result(patient_id:str,workspace:Literal['main','cross-check']='main'):
        if not patient_id.strip():raise HTTPException(422,'请指定患者标识')
        result=await asyncio.to_thread(latest_saved_result,s.runs_dir,s.mode,
            s.public()['source_name'],patient_id,workspace)
        if result is not None:return result
        raise HTTPException(404,'该患者在当前页面尚无保存的成功结果')

    @app.get('/case-experience/v1/matcher/catalog')
    async def catalog():
        try:
            rows=await asyncio.to_thread(summary.catalog) if summary else (await gateway.catalog() if gateway else await MatcherClient(s,http).catalog())
            return {'trusted_for_recall':s.mode=='live','cases':rows}
        except Exception:
            raise HTTPException(502,'病例匹配服务暂不可用')

    @app.get('/case-experience/v1/context/{patient_id}')
    async def patient_context(patient_id:str,anchor_time:str|None=None):
        source=summary or gateway
        if not source:raise HTTPException(404,'当前传输未配置上下文源')
        try:return await source.context(patient_id,anchor_time=anchor_time)
        except ValueError as exc:
            if str(exc)=='PATIENT_NOT_FOUND_IN_CURRENT_SOURCE':
                raise HTTPException(404,'当前连接的病例来源中未找到该患者，请核对患者标识和数据来源。')
            if str(exc)=='NO_TIMESTAMPED_ORIGINAL_PROGRESS_DOCUMENT':
                raise HTTPException(422,'该患者有原始记录，但未找到带可靠文书时间的病程记录，无法自动载入上下文。')
            if str(exc).startswith('SUMMARY_'):
                raise HTTPException(422,'该摘要缺少可靠日期或可解析的日期段落，无法载入上下文。')
            raise HTTPException(422,str(exc))
        except Exception:raise HTTPException(502,'病例上下文来源暂不可用')

    @app.get('/case-experience/v1/matcher/health')
    async def matcher_health():
        try:return await matcher.status()
        except Exception:raise HTTPException(502,'循迹服务暂不可用')

    @app.post('/case-experience/v1/matcher/recall')
    async def matcher_recall(req:BuildRequest):
        if not engine.retriever:raise HTTPException(404,'演示模式不调用循迹')
        from .matcher_retriever import query_documents
        if req.analysis_scope=='strict_historical':
            raise HTTPException(422,'共享召回基于回顾性摘要，不能用于严格历史预测')
        try:
            async with asyncio.timeout(min(req.timeout_ms or s.timeout_ms,s.max_timeout_ms)/1000):
                return await matcher.recall({'query_patient_id':req.query_patient_id,'anchor_time':req.query_anchor_time.isoformat(),
                        'analysis_scope':req.analysis_scope,
                        'documents':query_documents(req),'excluded_patient_ids':req.excluded_patient_ids,'top_k':20})
        except Exception:raise HTTPException(502,'循迹召回失败或超时')

    @app.get('/case-experience/v1/demo-request')
    async def demo_request():
        if s.mode!='demo':raise HTTPException(404,'仅演示模式提供合成输入')
        from .demo import sample_request
        return sample_request()

    static=Path(__file__).parent/'static'
    app.mount('/static',StaticFiles(directory=static),name='static')
    @app.get('/')
    async def home():return FileResponse(static/'index.html')
    @app.get('/cross-check')
    async def cross_check_page():return FileResponse(static/'cross-check.html')
    from .safe_logging import install_safe_access_logging
    install_safe_access_logging(app)
    return app
