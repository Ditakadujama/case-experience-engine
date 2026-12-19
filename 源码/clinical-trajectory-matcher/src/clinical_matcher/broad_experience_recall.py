"""Independent lexical state recall over existing facts; no trajectory gate or new index."""
import asyncio
import math
from datetime import date
from .engine import Engine
from .experience_recall import API_VERSION, source_snapshot
from .retrieval import tokenize

SCOPE = '宽松历史状态召回：仅表示词项相关，未确认临床可比性；不要求轨迹对齐或最低相似度。'


def state_candidates(cases, query_text, excluded, followup_days=3):
    """Later dates are an availability gate, never outcome features in the score."""
    query = set(tokenize(query_text))
    ranked = []
    for cid, candidate in cases.items():
        if candidate['input_kind'] != 'summary_day' or candidate['patient_id'] in excluded:
            continue
        facts = [f for f in candidate['facts'] if f.role == 'current']
        days = {date.fromisoformat(r['date']) for r in candidate['records'] if r.get('date')}
        by_day = {}
        for f in facts:
            day = f.event_time.date() if f.event_time and f.time_precision != 'unknown' else f.archive_date
            days.add(day)
            # Quotes can contain copied, later material. Score only bound state fields.
            text = ' '.join(str(getattr(f, key, '') or '') for key in
                            ('concept', 'raw_concept', 'system', 'site', 'state', 'severity', 'polarity'))
            by_day.setdefault(day, set()).update(tokenize(text))
        windows = []
        for day, tokens in by_day.items():
            if not any(0 < (later-day).days <= followup_days for later in days):
                continue
            overlap = query & tokens
            score = len(overlap) / math.sqrt(max(len(query), 1)*max(len(tokens), 1))
            windows.append((score, day, sorted(overlap)[:30]))
        if not windows:
            continue
        score, anchor, terms = max(windows, key=lambda x: (x[0], x[1]))
        ranked.append({'case_id': cid, 'patient_id': candidate['patient_id'],
                       'anchor_date': str(anchor), 'similarity_score': round(score, 6),
                       'rerank_score': round(score, 6), 'matched_terms': terms,
                       'comparability': 'UNCONFIRMED', 'recall_mode': 'broad',
                       'warnings': [*candidate.get('warnings', []), SCOPE]})
    return sorted(ranked, key=lambda x: (-x['similarity_score'], x['case_id']))


async def recall(settings, store, providers, request, progress=None):
    # Request validation enforces query dates. No LLM extraction, embeddings, or
    # persisted query facts are necessary for this independent lexical method.
    if progress: progress(.1, '复用已有病例事实，按已知状态宽松召回')
    cases = await asyncio.to_thread(Engine(settings.recall_index(), store, providers).load_recall_cases)
    excluded = set(request.excluded_patient_ids) | {request.query_patient_id}
    eligible = {cid: c for cid, c in cases.items()
                if c['input_kind'] == 'summary_day' and c['patient_id'] not in excluded}
    ranked = state_candidates(eligible, '\n'.join(d.text for d in request.documents), excluded)
    output = []; seen = set(); rejected = []
    for item in ranked:
        if item['patient_id'] in seen: continue
        try: proof = await asyncio.to_thread(source_snapshot, store, eligible[item['case_id']])
        except ValueError as exc:
            rejected.append({'case_id': item['case_id'], 'reason': str(exc)}); continue
        seen.add(item['patient_id'])
        output.append({**item, 'source_snapshot': proof})
        if len(output) >= request.top_k: break
    if progress: progress(1, '宽松经验候选召回完成')
    return {'api_version': API_VERSION, 'recall_mode': 'broad', 'candidates': output,
            'query_analysis_scope':request.analysis_scope,
            'query_document_provenance':[document.model_dump(mode='json',exclude={'text'}) for document in request.documents],
            'recalled': len(ranked), 'eligible_cases': sum(bool(c['facts']) for c in eligible.values()),
            'unindexed_cases': sum(not c['facts'] for c in eligible.values()),
            'source': settings.source_db_name+'.'+settings.source_table,
            'source_rejections': rejected, 'query_indexing': False,
            'configuration': settings.public(), 'scope': SCOPE,
            'followup_hours': 72, 'minimum_similarity': None}
