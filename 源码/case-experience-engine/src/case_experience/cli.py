import argparse
import asyncio
import json
from pathlib import Path
import httpx
from .config import Settings
from .models import Timeline, AnswerRequest
from .summary_index import create_index
from .adapters import MatcherClient, RawTimelineClient, load_context
from .private_io import write_private_text


def write_json(path,value):
    p=Path(path);p.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    write_private_text(p,json.dumps(value,ensure_ascii=False,indent=2,default=str))


async def sync(s,limit):
    if s.mode!='live':raise ValueError('sync-matcher 仅用于真实模式')
    # Compatibility command: inspecting shared recall must not build a second index.
    async with httpx.AsyncClient(timeout=s.http_timeout_seconds,trust_env=False) as client:
        status=await MatcherClient(s,client).status()
        print(json.dumps({'retrieval_backend':'matcher','local_index_created':False,**status},ensure_ascii=False))


async def run(s,args):
    from .app import create_app
    if args.input:
        raw=json.loads(Path(args.input).read_text())
    elif s.mode=='demo':
        from .demo import sample_request
        raw=sample_request(args.question or '为什么乳酸持续偏高？').model_dump(mode='json')
    else:
        if not args.patient_id:raise ValueError('需要 --patient_id 或 --input')
        if s.source_kind=='icu_summary':
            from .summary_source import SummarySource
            raw=await SummarySource(s).context(args.patient_id,anchor_time=args.anchor)
        elif s.transport=='ssh':
            from .ssh_transport import SSHGateway
            gateway=SSHGateway(s)
            try:raw=await gateway.context(args.patient_id,anchor_time=args.anchor)
            finally:gateway.close()
        else:
            async with httpx.AsyncClient(timeout=s.http_timeout_seconds,trust_env=False) as client:
                raw=await load_context(s,client,args.patient_id)
    if args.patient_id:raw['query_patient_id']=args.patient_id
    if args.question:raw['doctor_question']=args.question
    raw.pop('request_id',None)  # Every replay gets a fresh trace.
    raw['use_case']=not args.baseline
    request=AnswerRequest.model_validate(raw)
    app=create_app(s)
    async with app.router.lifespan_context(app):
        result=await app.state.engine.answer(request)
    from .run_manifest import export_run_manifest
    export_run_manifest(Path(s.runs_dir)/result['trace_id'],s)
    write_json(args.output,result)
    print(json.dumps({'status':result['status'],'experience':result['experience']['status'],'trace_id':result['trace_id'],'output':args.output},ensure_ascii=False))
    if result['status']!='READY':raise SystemExit(2)


def main():
    parser=argparse.ArgumentParser(description='独立病例经验服务')
    sub=parser.add_subparsers(dest='command',required=True)
    serve=sub.add_parser('serve');serve.add_argument('--demo',action='store_true');serve.add_argument('--port',type=int)
    ingest=sub.add_parser('import-timelines');ingest.add_argument('file');ingest.add_argument('--demo',action='store_true')
    sync_p=sub.add_parser('sync-matcher');sync_p.add_argument('--patients',type=int,default=100,help='兼容旧参数；当前只检查循迹状态，不复制或构建索引')
    run_p=sub.add_parser('run');run_p.add_argument('--input');run_p.add_argument('--patient_id');run_p.add_argument('--anchor',help='带时区的历史比较时点；省略时使用最新病程记录');run_p.add_argument('--question');run_p.add_argument('--demo',action='store_true');run_p.add_argument('--baseline',action='store_true');run_p.add_argument('--output',default='artifacts/answer.json')
    export=sub.add_parser('export-schema');export.add_argument('--output',default='docs/openapi.json')
    retention=sub.add_parser('trace-retention',help='预览或执行已复核的运行日志清理计划；未设置自动保留期')
    selection=retention.add_mutually_exclusive_group(required=True)
    selection.add_argument('--before',help='仅预览：带时区的清理截止时间')
    selection.add_argument('--apply-plan',help='执行此前保存的计划文件；资料变化时拒绝')
    retention.add_argument('--output',required=True,help='私有计划或执行回执的输出位置')
    args=parser.parse_args();s=Settings.load()
    if getattr(args,'demo',False):s=s.model_copy(update={'mode':'demo'})
    if args.command=='serve':
        import uvicorn
        from .app import create_app
        uvicorn.run(create_app(s),host=s.host,port=args.port or s.port)
    elif args.command=='import-timelines':
        if s.mode!='demo':raise ValueError('正式模式统一复用循迹索引；请在循迹中导入和构建病例')
        data=json.loads(Path(args.file).read_text());data=data if isinstance(data,list) else [data]
        timelines=[Timeline.model_validate(x) for x in data]
        if len({x.patient_id for x in timelines})>100:raise ValueError('第一阶段单批最多 100 位患者')
        if any(x.dataset!=('synthetic' if s.mode=='demo' else 'clinical') for x in timelines):raise ValueError('数据集与运行模式不一致')
        index=create_index(s)
        for t in timelines:index.ingest(t)
        print(json.dumps(index.stats()))
    elif args.command=='sync-matcher':
        if args.patients<0 or (s.source_kind!='icu_summary' and not 1<=args.patients<=100):raise ValueError('原始记录源单批限1..100，摘要源0表示全部')
        asyncio.run(sync(s,args.patients or None))
    elif args.command=='run':asyncio.run(run(s,args))
    elif args.command=='export-schema':
        from .app import create_app
        async def export_schema():
            app=create_app(s)
            async with app.router.lifespan_context(app):write_json(args.output,app.openapi())
        asyncio.run(export_schema())
    elif args.command=='trace-retention':
        from .retention import plan_retention,apply_retention
        if args.before is not None:
            result=plan_retention(s.runs_dir,args.before)
            write_json(args.output,result)
            print(json.dumps({'mode':'PREVIEW_ONLY','candidate_count':result['candidate_count'],
                              'candidate_bytes':result['candidate_bytes'],'skipped':result['skipped']}))
        else:
            result=apply_retention(s.runs_dir,json.loads(Path(args.apply_plan).read_text()))
            write_json(args.output,result)
            print(json.dumps({'status':result['status'],'deleted_count':result['deleted_count']}))


if __name__=='__main__':main()
