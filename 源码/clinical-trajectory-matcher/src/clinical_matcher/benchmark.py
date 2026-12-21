"""Repeat-call benchmark for the experience recall worker.

Returns only aggregate, JSON-serializable statistics. Query text, facts, case
identifiers and patient identifiers are kept in memory for comparison and are
never included in the returned value.
"""
import hashlib
import json
import math
from time import monotonic

from . import experience_recall

REPEATS = 3
TOP_N = 20


def _canonical_sha256(value):
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
    ).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _duration_ms(started):
    elapsed = (monotonic() - started) * 1000.0
    if not math.isfinite(elapsed) or elapsed < 0:
        return 0.0
    return round(elapsed, 3)


def _ratio(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else 0.0


def _top_n_metrics(first, second):
    first_set = set(first)
    second_set = set(second)
    shared = len(first_set & second_set)
    union = len(first_set | second_set)
    largest = max(len(first), len(second))
    prefix = 0
    for left, right in zip(first, second):
        if left != right:
            break
        prefix += 1
    return {
        'run_pair': [None, None],
        'ordered_equal': first == second,
        'common_prefix_length': prefix,
        'position_matches': sum(left == right for left, right in zip(first, second)),
        'shared': shared,
        'union': union,
        'jaccard': _ratio(shared, union),
        'overlap': _ratio(shared, largest),
    }


async def benchmark(settings, store, providers, request):
    """Run three identical real recalls sequentially with one shared extract cache."""
    cache = experience_recall.TransientExtracts()
    runs = []

    for _ in range(REPEATS):
        hits_before = cache.hits
        started = monotonic()
        result = await experience_recall.recall(
            settings, store, providers, request, query_cache=cache
        )
        duration_ms = _duration_ms(started)

        query_facts = result.get('query_facts') or []
        candidates = result.get('candidates') or []
        top = []
        for candidate in candidates[:TOP_N]:
            case_id = candidate.get('case_id')
            top.append(case_id if isinstance(case_id, str) else json.dumps(case_id, sort_keys=True))
        extraction = (result.get('retrieval_audit') or {}).get('query_extraction') or {}
        reported_hits = extraction.get('hits')
        if not isinstance(reported_hits, int) or isinstance(reported_hits, bool):
            reported_hits = None

        runs.append({
            'duration_ms': duration_ms,
            'cache_hits': max(0, int(cache.hits - hits_before)),
            'reported_cache_hits': reported_hits,
            'query_fact_hash': _canonical_sha256(query_facts),
            'query_fact_count': len(query_facts),
            'returned_count': len(candidates),
            'top': top,
        })

    fact_hashes = [run['query_fact_hash'] for run in runs]
    top_lists = [run['top'] for run in runs]
    pairwise = []
    for i in range(REPEATS):
        for j in range(i + 1, REPEATS):
            metrics = _top_n_metrics(top_lists[i], top_lists[j])
            metrics['run_pair'] = [i, j]
            pairwise.append(metrics)

    return {
        'repeats': REPEATS,
        'durations_ms': [run['duration_ms'] for run in runs],
        'total_duration_ms': round(sum(run['duration_ms'] for run in runs), 3),
        'cache_hits': [run['cache_hits'] for run in runs],
        'cache_hits_total': sum(run['cache_hits'] for run in runs),
        'reported_cache_hits': [run['reported_cache_hits'] for run in runs],
        'cache_entries_after': len(cache.entries),
        'query_fact_hashes': fact_hashes,
        'query_fact_hashes_equal': len(set(fact_hashes)) == 1,
        'query_fact_hash_matches_first': [value == fact_hashes[0] for value in fact_hashes],
        'query_fact_counts': [run['query_fact_count'] for run in runs],
        'top_n': TOP_N,
        'top_n_sizes': [len(top) for top in top_lists],
        'returned_counts': [run['returned_count'] for run in runs],
        'top_n_ordered_consistent': all(top == top_lists[0] for top in top_lists),
        'top_n_ordered_matches_first': [top == top_lists[0] for top in top_lists],
        'top_n_pairwise': pairwise,
        'top_n_min_shared': min((pair['shared'] for pair in pairwise), default=0),
        'top_n_min_jaccard': min((pair['jaccard'] for pair in pairwise), default=0.0),
        'top_n_min_overlap': min((pair['overlap'] for pair in pairwise), default=0.0),
    }
