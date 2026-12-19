import argparse
import asyncio
import json
from pathlib import Path
from .config import Settings
from .store import Store
from .ingest import MySQLSource
from .engine import Engine
from .models import SearchRequest
from .providers import Providers


def main():
    parser=argparse.ArgumentParser(description='病例关系与病程匹配工作台')
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('serve');sub.add_parser('status');sub.add_parser('probe');sub.add_parser('seed-demo')
    p=sub.add_parser('source-profile')
    p=sub.add_parser('sync');p.add_argument('--patients',type=int,default=100);p.add_argument('--offset',type=int,default=0);p.add_argument('--row-limit',type=int,default=100000)
    p=sub.add_parser('build');p.add_argument('--case',action='append',default=[])
    p=sub.add_parser('search');p.add_argument('case_id');p.add_argument('--cutoff',required=True);p.add_argument('--focus',action='append',default=[]);p.add_argument('--top-k',type=int,default=5);p.add_argument('--output',type=Path)
    p=sub.add_parser('export-provider-audit');p.add_argument('--source-dir',type=Path);p.add_argument('--output',type=Path,required=True);p.add_argument('--job-id');p.add_argument('--run-id')
    args=parser.parse_args();s=Settings.load()
    if args.command=='export-provider-audit':
        from .provider_audit import export_provider_audit,AuditStorageError
        source=args.source_dir or s.provider_audit_dir
        if source is None:parser.error('请提供私有模型调用审计目录')
        try:result=export_provider_audit(source,args.output,job_id=args.job_id,run_id=args.run_id)
        except (ValueError,AuditStorageError) as exc:parser.error(str(exc))
        print(json.dumps({'calls':result['calls'],'http_received':result['http_received'],'pending':result['pending'],'semantic_validation':result['semantic_validation']}));return
    store=Store(s)
    if args.command=='serve':
        import uvicorn
        from .app import create_app
        uvicorn.run(create_app(s),host=s.host,port=s.port);return
    if args.command=='status':result={'settings':s.public(),'cases':store.cases(s.fingerprint()),'usage':store.usage_summary()}
    elif args.command=='probe':result=asyncio.run(Providers(s,store).probe())
    elif args.command=='seed-demo':
        from .demo import demo_rows
        result={'dataset':'synthetic',**store.import_rows(demo_rows())}
    elif args.command=='source-profile':result=MySQLSource(s).profile()
    elif args.command=='sync':
        rows,report=MySQLSource(s).read(args.patients,args.row_limit,args.offset,True)
        result={**store.import_rows(rows),'source_report':report}
    elif args.command=='build':result=asyncio.run(Engine(s,store).build(args.case,lambda p,m:print(f'{p:.0%} {m}',flush=True)))
    elif args.command=='search':
        result=asyncio.run(Engine(s,store).search(SearchRequest(case_id=args.case_id,cutoff=args.cutoff,focus=args.focus,top_k=args.top_k)))
        if args.output:args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2))
        result={'id':result['id'],'candidates':len(result['candidates']),'strict':sum(c['group']=='strict' for c in result['candidates'])}
    print(json.dumps(result,ensure_ascii=False,indent=2,default=str))


if __name__=='__main__':main()
