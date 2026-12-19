"""Reviewer workbench for held trajectory scorings.

Blind by construction: it reads only the anonymised predictions, the frozen gold
labels and the source their quotes bind to. It never opens the blind map.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_trajectory3_pilot as pilot
import run_trajectory50_experiment as r50
import score_trajectory_experiment as scorer
import score_trajectory50_experiment as wrapper

EXPERIMENT = wrapper.EXPERIMENT
DEFAULT_OUT = wrapper.DEFAULT_OUT
read = r50.read


def load(out_dir):
    cases, identities = scorer.load_cases(EXPERIMENT)
    results = {}
    for qid in cases:
        path = out_dir / 'results' / f'{qid}.json'
        if path.exists():
            results[qid] = read(path)
    return cases, identities, results


def detail(qid, case, result):
    lines = [f"=== {qid}  status={result['status']}  predictions={len(case['predictions'])} "
             f"gold_events={len(case['gold'])} ==="]
    lines.append('--- ANONYMOUS PREDICTIONS ---')
    for p in case['predictions']:
        lines.append(f"  [{p['prediction_index']}] ({p['category']}) {p['event']}")
    lines.append('--- FROZEN GOLD EVENTS ---')
    for g in case['gold']:
        quote = g['evidence'][0]['quote'][:90].replace('\n', ' ')
        lines.append(f"  {g['id']} {g['event_date']} ({g['category']}) {g['event']}")
        lines.append(f"        evidenced by {g['evidence'][0]['document_id']}: {quote}")
    lines.append('--- AUTOMATIC JUDGEMENTS ---')
    for row in result.get('judgements', []):
        lines.append(f"  [{row['prediction_index']}] {row['classification']} {row['gold_event_ids']} :: "
                     f"{row['reason'][:220]}")
    lines.append('--- HOLDS ---')
    lines.append(json.dumps(result.get('review_holds', []), ensure_ascii=False, indent=1))
    return '\n'.join(lines)


def extract(case, refs):
    docs = {d['document_id']: d for d in case['source']['baseline_documents'] + case['source']['documents']}
    out = []
    for ref in refs:
        document_id, marker = ref[0], ref[1]
        stop = ref[2] if len(ref) > 2 else None
        text = docs[document_id]['text']
        start = text.index(marker)
        end = text.index(stop, start) + len(stop) if stop else ((text.find('\n', start) + 1 or len(text)))
        quote = text[start:end if stop else (text.find('\n', start) if text.find('\n', start) != -1 else len(text))]
        assert len(quote) <= 1000, (document_id, len(quote))
        out.append({'document_id': document_id, 'quote': quote})
    return out


def evidence_for(case, row):
    if row.get('evidence_from_gold'):
        book = {g['id']: g for g in case['gold']}
        quotes = []
        for gid in row['evidence_from_gold']:
            for ref in book[gid]['evidence']:
                if ref not in quotes and len(quotes) < 4:
                    quotes.append(ref)
        return quotes
    if row.get('gold_event_ids'):
        book = {g['id']: g for g in case['gold']}
        quotes = []
        for gid in row['gold_event_ids']:
            for ref in book[gid]['evidence']:
                if ref not in quotes and len(quotes) < 4:
                    quotes.append(ref)
        return quotes
    if row.get('evidence_refs'):
        return extract(case, row['evidence_refs'])
    return row.get('evidence', [])


def merge(auto_rows, mine, indices, case=None):
    book = {r['prediction_index']: r for r in auto_rows}
    known = {r['prediction_index'] for r in mine}
    assert known <= set(indices), f'OVERRIDE_ON_UNHELD_INDEX {sorted(known - set(indices))}'
    rows = []
    for index in indices:
        if index in known:
            row = next(r for r in mine if r['prediction_index'] == index)
            row = {'prediction_index': index, 'classification': row['classification'],
                   'gold_event_ids': row.get('gold_event_ids', []),
                   'evidence': evidence_for(case, row), 'reason': row['reason']}
        else:
            assert index in book, f'MISSING_AUTOMATIC_ROW {index}'
            row = book[index]
        rows.append(row)
    return rows


def write_reviews(decisions, out_dir, reviewer='execution_agent_not_doctor'):
    cases, identities, results = load(out_dir)
    written = []
    for qid, value in decisions.items():
        assert qid in cases, f'UNKNOWN_QID {qid}'
        case = cases[qid]
        result = results[qid]
        indices = [p['prediction_index'] for p in case['predictions']]
        try:
            rows = merge(result.get('judgements', []), value.get('judgements', []), indices, case)
        except AssertionError as exc:
            raise AssertionError(f'{qid}: {exc}')
        payload = {'reviewer': reviewer, 'stage': 'blind_trajectory_match_review',
                   'reason': value['reason'], 'result_sha256': pilot.previous.sha(out_dir / 'results' / f'{qid}.json'),
                   'judgements': rows, 'review_notes': value.get('notes', [])}
        path = out_dir / 'evaluator_only' / 'reviews' / f'{qid}.json'
        r50.write(path, payload)
        checked = scorer.checked_review(out_dir, qid, case, result)
        assert checked is not None, f'REVIEW_NOT_ACCEPTED {qid}'
        written.append(qid)
    print(json.dumps({'written': len(written), 'qids': written}, ensure_ascii=False))


def brief(qid, case, result):
    holds = {h.get('prediction_index'): h for h in result.get('review_holds', [])}
    prints = [f"## {qid}  gold={len(case['gold'])} preds={len(case['predictions'])}"]
    prints.append('  GOLD: ' + ' | '.join(f"{g['id']}:{g['event'][:46]}" for g in case['gold']))
    for p in case['predictions']:
        index = p['prediction_index']
        if index not in holds:
            continue
        hold = holds[index]
        prints.append(f"  PRED[{index}] ({p['category']}) {p['event']}")
        prints.append(f"    hold={hold['reason']} {json.dumps({k: v for k, v in hold.items() if k not in ('prediction_index', 'reason')}, ensure_ascii=False)}")
    if holds and next(iter(holds)) is None:
        prints.append('  WHOLE_CALL_FAILED ' + json.dumps(result.get('review_holds'), ensure_ascii=False)[:200])
    return '\n'.join(prints)


def grep(qid, case, pattern):
    import re
    docs = {d['document_id']: d for d in case['source']['baseline_documents'] + case['source']['documents']}
    hits = []
    for document_id, d in docs.items():
        for line in re.split(r'[\n。；;]', d['text']):
            if pattern in line:
                hits.append(f"  {document_id} {d['document_time'][:10]}: {line.strip()[:150]}")
    print(f'--- GREP {qid} / {pattern}: {len(hits)} hits (baseline+hidden) ---')
    for line in hits[:40]:
        print(line)


def pending(out_dir, limit=None):
    cases, identities, results = load(out_dir)
    todo = []
    for qid in sorted(cases):
        result = results.get(qid)
        if result is None:
            todo.append((qid, 'NOT_SCORED', None, None)); continue
        if result['status'] in ('READY', 'GENERATION_FAILED'):
            continue
        if (out_dir / 'evaluator_only/reviews' / f'{qid}.json').exists():
            continue
        todo.append((qid, 'NEEDS_REVIEW', cases[qid], result))
    if limit:
        todo = todo[:limit]
    return todo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['list', 'show', 'write', 'grep', 'brief'])
    parser.add_argument('qids', nargs='*')
    parser.add_argument('--output-dir', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--decisions', type=Path)
    args = parser.parse_args()
    if args.action == 'list':
        todo = pending(args.output_dir)
        print(f'PENDING {len(todo)}')
        for qid, kind, case, result in todo:
            if kind == 'NOT_SCORED':
                print(qid, kind); continue
            holds = [h.get('prediction_index') for h in result.get('review_holds', [])]
            print(qid, kind, 'held', holds, 'auto_rows', len(result.get('judgements', [])))
    elif args.action == 'show':
        cases, identities, results = load(args.output_dir)
        for qid in args.qids:
            print(detail(qid, cases[qid], results[qid]))
            print()
    elif args.action == 'brief':
        cases, identities, results = load(args.output_dir)
        todo = pending(args.output_dir)
        picked = args.qids or [q for q, _, _, _ in todo]
        for qid in picked:
            print(brief(qid, cases[qid], results[qid]))
    elif args.action == 'grep':
        cases, identities, results = load(args.output_dir)
        for spec in args.qids:
            qid, pattern = spec.split(':', 1)
            grep(qid, cases[qid], pattern)
    else:
        decisions = json.loads(Path(args.decisions).read_text(encoding='utf-8'))
        write_reviews(decisions, args.output_dir)


if __name__ == '__main__':
    main()
