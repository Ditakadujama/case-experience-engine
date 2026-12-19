"""Run real model APIs on synthetic engineering cases; emit no real patient text."""
import argparse
import asyncio
import json
from pathlib import Path
from dataclasses import replace
from clinical_matcher.config import Settings
from clinical_matcher.store import Store
from clinical_matcher.engine import Engine
from clinical_matcher.demo import demo_rows
from clinical_matcher.models import SearchRequest


def validation_settings(s):
    # Keep synthetic fixtures and vectors outside the real patient's working set.
    return replace(s,database=s.root/'artifacts/synthetic-validation-state',state_db_user='',
                   source_db_name='',qdrant_url='',qdrant_path=s.root/'artifacts/synthetic-validation-qdrant')


async def main():
    parser=argparse.ArgumentParser();parser.add_argument('--skip-build',action='store_true');args=parser.parse_args()
    s=validation_settings(Settings.load());st=Store(s);rows=demo_rows();st.import_rows(rows)
    cases={r.metadata['demo_scenario']:r.case_key for r in rows}
    engine=Engine(s,st)
    report={'kind':'real API engineering validation using synthetic cases','configuration':s.public()}
    if not args.skip_build:
        report['build']=await engine.build(list(cases.values()),lambda p,m:print(f'{p:.0%} {m}',flush=True))
    query=cases['query'];result=await engine.search(SearchRequest(case_id=query,cutoff='2026-01-03',top_k=10),lambda p,m:print(f'{p:.0%} {m}',flush=True))
    outcomes={name:next(({'group':c['group'],'coverage':c['alignment']['coverage'],'score':c['alignment']['score'],'conflicts':c['conflicts'],'gaps':c['gaps'],'pace':c['alignment'].get('pace')} for c in result['candidates'] if c['case_id']==cid),None) for name,cid in cases.items() if name!='query'}
    report.update({'result_id':result['id'],'outcomes':outcomes,'checks':{
        'positive_case_returned_strict':bool(outcomes['slower'] and outcomes['slower']['group']=='strict'),
        'negative_cases_not_strict':all(outcomes[n] and outcomes[n]['group']!='strict' for n in cases if n not in ('query','slower')),
        'source_isolation':result['dataset']=='synthetic' and result['eligible_cases']==7}})
    output=s.root/'artifacts/live_validation.json';output.parent.mkdir(exist_ok=True);output.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
    if not all(report['checks'].values()):raise SystemExit(1)


if __name__=='__main__':asyncio.run(main())
