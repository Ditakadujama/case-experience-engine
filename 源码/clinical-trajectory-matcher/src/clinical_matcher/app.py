import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from .config import Settings
from .store import Store
from .models import SearchRequest, FeedbackRequest, SyncRequest, BuildRequest, ExperienceRecallRequest
from .ingest import MySQLSource
from .providers import Providers, ProviderError
from .engine import Engine
from .evaluation import metrics
from .summary import SCOPE
from .public_errors import safe_error,error_details,public_job
from .provider_audit import current_provider_job
import pymysql
from starlette.middleware.trustedhost import TrustedHostMiddleware


def create_app(settings=None,providers=None):
    s=settings or Settings.load();store=Store(s);tasks=set();serial=asyncio.Semaphore(1)
    from .experience_recall import TransientExtracts
    query_cache = TransientExtracts()
    @asynccontextmanager
    async def lifespan(app):
        store.interrupt_stale_jobs()
        yield
        for t in tasks:t.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        query_cache.entries.clear()
    app=FastAPI(
        title='病程匹配 API', version='0.2.0', lifespan=lifespan,
        description='以本机 MySQL chat_history02.icu_disease_summary 为只读原始输入的病例匹配服务。',
    )
    app.add_middleware(TrustedHostMiddleware,allowed_hosts=['127.0.0.1','localhost','[::1]','testserver',s.host])
    app.state.store=store;app.state.settings=s
    def provider():return providers or Providers(s,store)
    def submit(kind,work):
        job_id=store.job_create(kind)
        async def run():
            context_token=current_provider_job.set(job_id)
            try:
                async with serial:
                    store.job_update(job_id,'running',0,'开始处理')
                    def progress(value,message):store.job_update(job_id,'running',value,message)
                    value=await work(progress)
                    store.job_update(job_id,'completed',1,'处理完成',value)
            except asyncio.CancelledError:store.job_update(job_id,'interrupted',0,'任务中断，可重新运行');raise
            except Exception as exc:store.job_update(job_id,'failed',0,safe_error(exc),{'error':error_details(exc)})
            finally:current_provider_job.reset(context_token)
        task=asyncio.create_task(run());tasks.add(task);task.add_done_callback(tasks.discard)
        return {'job_id':job_id}

    @app.middleware('http')
    async def local_origin(request:Request,call_next):
        origin=request.headers.get('origin')
        if request.method not in ('GET','HEAD','OPTIONS') and origin:
            if urlsplit(origin).netloc!=request.headers.get('host'):
                return JSONResponse({'detail':'请求来源不匹配'},status_code=403)
        response=await call_next(request)
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Cache-Control']='no-store' if request.url.path.startswith('/api') else 'no-cache'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'"
        return response

    @app.get('/api/status')
    def status():return {'settings':s.public(),'cases':store.cases(s.fingerprint(),s.active_sources()),'jobs':[public_job(job) for job in store.jobs()],'usage':store.usage_summary()}
    @app.get('/api/healthz')
    def healthz():
        return {'ok':True,'source_table':s.source_table,'source_configured':bool(s.source_db_name and s.source_db_user)}
    @app.get('/api/cases')
    def cases(from_start_date:date|None=None):return store.cases(s.fingerprint(),s.active_sources(),str(from_start_date) if from_start_date else None)
    @app.get('/api/cases/{case_id}')
    def case(case_id:str,cutoff:date|None=None):
        rows=store.rows(case_id,str(cutoff) if cutoff else None,s.active_sources())
        if not rows:raise HTTPException(404,'没有找到病例')
        records=[]
        for row in rows:
            ex=store.get_extract(row,s.fingerprint())
            records.append({'record_key':row.record_key,'date':str(row.archive_date),'status':ex.status if ex else 'pending',
                'facts':[f.model_dump(mode='json') for f in ex.facts] if ex else [],'warnings':ex.warnings if ex else row.metadata.get('projection_warnings',[]),
                'content_hash':row.content_hash,'fields':row.fields,'input_kind':row.input_kind,
                'summary_through_date':row.metadata.get('summary_through_date'),'episode_start':row.metadata.get('episode_start')})
        patient_id=store.patient_labels([rows[0].patient_key]).get(rows[0].patient_key,rows[0].patient_key)
        return {'case_id':case_id,'label':'患者 '+patient_id,'records':records,'warnings':[SCOPE] if rows[0].input_kind=='summary_day' else []}
    @app.get('/api/source/profile')
    async def source_profile():
        try:return await asyncio.to_thread(MySQLSource(s).profile)
        except Exception as e:return {'available':False,'reason':safe_error(e)}
    @app.post('/api/source/sync',status_code=202)
    async def sync(req:SyncRequest):
        async def work(progress):
            progress(.1,'从源表只读获取病例')
            rows,source_report=await asyncio.to_thread(MySQLSource(s).read,req.patient_limit,req.row_limit,req.patient_offset,True)
            progress(.55,'正在保存源快照和日期观察片段')
            return {**store.import_rows(rows), 'source_report':source_report}
        return submit('sync',work)
    @app.post('/api/build',status_code=202)
    async def build(req:BuildRequest):
        async def work(progress):
            remaining=(req.stop_at-datetime.now(timezone.utc)).total_seconds() if req.stop_at else None
            if remaining is not None and remaining<=0:
                return {'paused':True,'reason':'window_closed'}
            timeout=asyncio.timeout(remaining)
            try:
                async with timeout:
                    return await Engine(s,store,provider()).build(req.case_ids,progress,reuse_partial=req.reuse_partial, vectors_only=req.vectors_only, include_kinds=req.include_kinds)
            except TimeoutError:
                if not timeout.expired():raise
                return {'paused':True,'reason':'window_closed'}
        return submit('build',work)
    @app.post('/api/demo')
    def demo():
        from .demo import demo_rows
        return {'dataset':'synthetic',**store.import_rows(demo_rows())}
    @app.post('/api/search',status_code=202)
    async def search(req:SearchRequest):return submit('search',lambda p:Engine(s,store,provider()).search(req,p))
    @app.post('/api/experience-recall',status_code=202)
    async def experience_recall(req:ExperienceRecallRequest):
        from .experience_recall import recall
        return submit('experience_recall',lambda p:recall(s,store,provider(),req,p,query_cache=query_cache))
    @app.post('/api/experience-recall-broad',status_code=202)
    async def experience_recall_broad(req:ExperienceRecallRequest):
        from .broad_experience_recall import recall
        return submit('experience_recall_broad',lambda p:recall(s,store,provider(),req,p))
    @app.get('/api/experience-status')
    def experience_status():
        from .experience_recall import API_VERSION
        return {'api_version':API_VERSION,'source':s.source_db_name+'.'+s.source_table,
                **store.recall_status(s.recall_index().fingerprint(),s.active_sources()),
                'retrieval_backend':'existing_matcher','query_indexing':False}
    @app.post('/api/probe',status_code=202)
    async def probe():return submit('probe',lambda p:provider().probe())
    @app.get('/api/jobs/{job_id}')
    def job(job_id:str):
        result=store.job(job_id)
        if result is None:raise HTTPException(404,'任务不存在')
        return public_job(result)
    @app.get('/api/results')
    def results():return [{'id':r['id'],'created_at':r['created_at'],'query_label':r['query_label'],'request':r['request'],'count':len(r['candidates'])} for r in store.results()]
    @app.get('/api/results/{result_id}')
    def result(result_id:str):
        r=store.result(result_id)
        if r is None:raise HTTPException(404,'结果不存在')
        r['feedback']=[f for f in store.all_feedback() if f['result_id']==result_id]
        return r
    @app.get('/api/results/{result_id}/query')
    def result_query(result_id:str):
        r=store.result(result_id)
        if r is None:raise HTTPException(404,'结果不存在')
        return store.result_query(r)
    @app.post('/api/feedback')
    def feedback(req:FeedbackRequest):
        try:store.feedback(req)
        except ValueError as e:raise HTTPException(422,safe_error(e)) from e
        return {'saved':True}
    @app.get('/api/evaluation')
    def evaluation():return metrics(store)
    @app.get('/api/evidence/{record_key}')
    def evidence(record_key:str,content_hash:str):
        with store.connection() as c:
            row=c.execute('SELECT payload FROM record_versions WHERE record_key=? AND content_hash=?',(record_key,content_hash)).fetchone()
        if not row:raise HTTPException(404,'证据版本不存在')
        import json
        v=json.loads(row[0]);meta=v.get('metadata',{})
        return {'date':v['archive_date'],'fields':v['fields'],'input_kind':v.get('input_kind','archive'),
                'source_record_key':meta.get('source_record_key'),'source_content_hash':meta.get('source_content_hash'),
                'summary_through_date':meta.get('summary_through_date'),'segments':meta.get('segments',[]),
                'scope':SCOPE if v.get('input_kind')=='summary_day' else ''}
    static=Path(__file__).parent/'static'
    app.mount('/static',StaticFiles(directory=static),name='static')
    @app.get('/')
    def index():return FileResponse(static/'index.html')
    from .safe_logging import install_safe_access_logging
    install_safe_access_logging(app)
    return app
