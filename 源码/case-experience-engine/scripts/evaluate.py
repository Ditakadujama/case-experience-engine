"""Offline only: B/D/E controls must never be served as clinical experience."""
import argparse,asyncio,json
from pathlib import Path
from case_experience.config import Settings
from case_experience.app import create_app
from case_experience.evaluation import synthetic_questions,evaluate

async def main():
    p=argparse.ArgumentParser();p.add_argument('--demo',action='store_true');p.add_argument('--questions');p.add_argument('--execute',action='store_true');p.add_argument('--clinician-materials',action='store_true');p.add_argument('--output',default='artifacts/evaluation');args=p.parse_args()
    s=Settings.load()
    if args.demo:s=s.model_copy(update={'mode':'demo'})
    if not args.questions and not args.demo:p.error('真实评测必须提供 --questions JSON 文件')
    rows=json.loads(Path(args.questions).read_text()) if args.questions else synthetic_questions()
    app=create_app(s)
    async with app.router.lifespan_context(app):report=await evaluate(app.state.engine,rows,args.output,args.execute,include_clinician_materials=args.clinician_materials)
    print(json.dumps(report,ensure_ascii=False))

asyncio.run(main())
