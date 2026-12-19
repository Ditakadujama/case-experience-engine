"""Reproducible local search check; uses real configured APIs, no doctor feedback.

Reports contain internal case/result IDs and counters, not patient IDs or source text.
Run with the frontend stopped when using embedded Qdrant.
"""
import argparse
import asyncio
from collections import Counter
import json
import time
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5, uuid4

from clinical_matcher.config import Settings
from clinical_matcher.engine import Engine
from clinical_matcher.models import SearchRequest
from clinical_matcher.providers import Providers
from clinical_matcher.retrieval import HybridRetriever, documents
from clinical_matcher.app import safe_error
from clinical_matcher.store import Store
from clinical_matcher.trajectory import focus_concepts
from clinical_matcher.vectors import QdrantIndex


class MeasuredProviders(Providers):
    def __init__(self, settings, store):
        super().__init__(settings, store)
        self.counts = Counter()

    async def post(self, role, base, key, model, path, payload):
        self.counts[role + '_requests'] += 1
        if role == 'reranker':
            self.counts['reranker_pairs'] += len(payload['documents'])
        return await super().post(role, base, key, model, path, payload)


class ReplayStore(Store):
    """Never write substituted-vector results to real search history or evaluation."""
    def save_result(self,result):
        result['id']='offline-'+uuid4().hex
        return result


class ReplayProviders:
    """Exercise retrieval with stored document vectors, not a substitute quality eval."""
    def __init__(self,index,docs,configuration):
        self.index=index;self.counts=Counter()
        self.ids={d['text']:str(uuid5(NAMESPACE_URL,f"{configuration}:{d['fact_id']}:{d['text']}")) for d in docs}

    async def embed(self,texts,query=False):
        assert query, 'Replay must not construct or write a document index'
        ids=[self.ids[text] for text in texts]
        points=self.index.client.retrieve(self.index.collection,list(dict.fromkeys(ids)),with_vectors=True)
        vectors={str(p.id):p.vector for p in points}
        self.counts['stored_document_vectors']+=len(ids)
        return [vectors[pid] for pid in ids]


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=float, default=300)
    parser.add_argument('--full', action='store_true')
    parser.add_argument('--replay', action='store_true',help='Offline engineering check using stored document vectors; no search results or feedback saved')
    args = parser.parse_args()
    if args.replay and args.full:parser.error('--full requires real APIs and cannot use --replay')
    settings = Settings.load()
    store = ReplayStore(settings) if args.replay else Store(settings)
    engine = Engine(settings, store)
    started = time.perf_counter()
    cases = engine.load_cases()
    visible = {k: c for k, c in cases.items() if str(c['rows'][0].archive_date) >= '2026-06-01'}
    usable = {k: c for k, c in visible.items() if not c['missing_records'] and focus_concepts(c['facts'])}
    ordered = sorted(usable, key=lambda k: (len(cases[k]['rows']), k))
    if not ordered:raise SystemExit('No usable built queries in the selected cohort')
    sample = list(dict.fromkeys(ordered[round((len(ordered)-1)*q)] for q in (0, .25, .5, .75, 1)))
    report = {'kind': 'offline document-vector replay; NOT live query API or clinical quality' if args.replay else 'engineering validation with real saved cases and configured APIs',
              'configuration': settings.public(), 'load_seconds': round(time.perf_counter()-started, 3),
              'visible_cases': len(visible), 'usable_queries': len(usable),
              'observation_status': dict(Counter(r['status'] for c in visible.values() for r in c['records'])),
              'samples': [], 'runs': []}
    index = QdrantIndex(settings)
    points = []
    offset = None
    if index.client.collection_exists(index.collection):
        while True:
            batch, offset = index.client.scroll(index.collection, limit=500, offset=offset,
                                                 with_payload=True, with_vectors=False)
            points.extend(p for p in batch if p.payload.get('configuration') == settings.fingerprint())
            if offset is None:
                break
    expected = {(cid, d['fact_id']) for cid,c in cases.items() for d in documents(c['facts'])}
    indexed = {(p.payload['case_id'], p.payload['fact_id']) for p in points}
    expected_points={str(uuid5(NAMESPACE_URL,f"{settings.fingerprint()}:{d['fact_id']}:{d['text']}")) for c in cases.values() for d in documents(c['facts'])}
    indexed_points={str(p.id) for p in points}
    report['index'] = {'points': len(points), 'cases': len({c for c, _ in indexed}),
                       'missing_current_fact_ids': len(expected-indexed), 'stale_fact_ids': len(indexed-expected),
                       'missing_document_points':len(expected_points-indexed_points),'stale_document_points':len(indexed_points-expected_points)}
    for cid in sample:
        c = cases[cid]
        focus = focus_concepts(c['facts'])
        report['samples'].append({'case_id': cid, 'days': len(c['rows']), 'facts': len(c['facts']),
            'focus_count': len(focus), 'query_documents': len(documents([f for f in c['facts'] if f.concept in focus])),
            'cutoff': str(c['rows'][-1].archive_date)})

    def save():
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')

    save()
    print(json.dumps({k:report[k] for k in ('visible_cases','usable_queries','index')}, ensure_ascii=False), flush=True)
    tasks = [(cid, 'vector') for cid in sample]
    if args.full:
        tasks.append((sample[len(sample)//2], 'full'))
    for cid, strategy in tasks:
        provider = ReplayProviders(index,documents(cases[cid]['facts']),settings.fingerprint()) if args.replay else MeasuredProviders(settings, store)
        request = SearchRequest(case_id=cid, cutoff=cases[cid]['rows'][-1].archive_date, strategy=strategy, top_k=5)
        run = {'case_id': cid, 'strategy': strategy}
        started = time.perf_counter()
        stages = []
        def progress(value, message):
            stages.append({'elapsed_s':round(time.perf_counter()-started,3),'progress':value})
        try:
            result = await asyncio.wait_for(Engine(settings,store,provider).search(request,progress), args.timeout)
            checks = {
                'self_and_same_patient_excluded': all(c['case_id'] != cid and cases[c['case_id']]['patient_key'] != cases[cid]['patient_key'] for c in result['candidates']),
                'query_cutoff': all(f['archive_date'] <= str(request.cutoff) for f in result['query_facts']),
                'no_strict_in_vector': strategy != 'vector' or all(c['group'] != 'strict' for c in result['candidates']),
                'candidates_returned': bool(result['candidates']),
                'snapshot_complete': store.result_query(result)['snapshot_complete'],
            }
            evidence_count = 0
            evidence_errors = 0
            for fact in result['query_facts'] + [f for c in result['candidates'] for f in c['facts']]:
                ev = fact['evidence']
                evidence_count += 1
                with store.connection() as conn:
                    source = conn.execute('SELECT payload FROM record_versions WHERE record_key=%s AND content_hash=%s',
                        (ev.get('source_record_key') or ev['record_key'],ev.get('source_content_hash') or ev['content_hash'])).fetchone()
                start = ev['source_start'] if ev.get('source_record_key') else ev['start']
                end = ev['source_end'] if ev.get('source_record_key') else ev['end']
                if not source or json.loads(source['payload'])['fields'][ev['field']][start:end] != ev['quote']:
                    evidence_errors += 1
            checks['evidence_positions'] = evidence_errors == 0
            run.update({'status':'completed','result_id':result['id'],'recalled':result['recalled'],
                        'groups':dict(Counter(c['group'] for c in result['candidates'])),
                        'returned':[c['case_id'] for c in result['candidates']],
                        'checks':checks,'evidence_checked':evidence_count,'evidence_errors':evidence_errors,
                        'duration_ms':result['duration_ms'],'rerank_audit':result.get('rerank_audit'),
                        'comparison':[{'case_id':c['case_id'],'group':c['group'],'problem_coverage':c.get('problem_comparison',{}).get('coverage'),
                                       'course_coverage':c['alignment'].get('coverage'),'conflicts':len(c['conflicts'])} for c in result['candidates']]})
        except Exception as exc:
            run.update({'status':'timeout' if isinstance(exc,TimeoutError) else 'failed','error_type':type(exc).__name__,'error':safe_error(exc)})
        run.update({'wall_seconds':round(time.perf_counter()-started,3),'api_calls':dict(provider.counts),'stages':stages})
        report['runs'].append(run)
        save()
        print(json.dumps(run,ensure_ascii=False),flush=True)
    if args.replay:
        cid=sample[len(sample)//2];query=cases[cid]
        others={k:c for k,c in cases.items() if k!=cid and c['patient_key']!=query['patient_key'] and c['dataset']==query['dataset'] and c['facts'] and not(query['clinical_hash'] and c['clinical_hash']==query['clinical_hash'])}
        provider=ReplayProviders(index,documents(query['facts']),settings.fingerprint())
        focus=focus_concepts(query['facts'])
        recalled=await HybridRetriever(provider,settings,settings.recall_per_channel).retrieve(query['facts'],others,focus)
        candidate_docs=sum(len(documents(others[c['case_id']]['facts'])) for c in recalled)
        query_docs=sum(max(1,len(documents([f for f in query['facts'] if f.concept==concept]))) for concept in focus)
        report['rerank_workload_estimate']={'basis':'offline recalled pool; actual live query pool may differ','case_id':cid,'recalled_cases':len(recalled),'candidate_documents':candidate_docs,'query_documents':query_docs,'uncached_requests':query_docs*((candidate_docs+31)//32),'document_pairs':query_docs*candidate_docs}
        print(json.dumps(report['rerank_workload_estimate']),flush=True)
    report['passed']=not report['index']['missing_document_points'] and all(r['status']=='completed' and all(r['checks'].values()) for r in report['runs'])
    save()
    if not report['passed']:raise SystemExit(1)


if __name__ == '__main__':
    asyncio.run(main())
