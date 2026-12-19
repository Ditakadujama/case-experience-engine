"""Unified adjudication workbench for the repaired regrading.

One decision per unique prediction per patient; every arm that used that exact
text inherits it, so identical predictions can no longer be graded differently.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import repair_trajectory50 as R  # noqa: E402
from reaudit_trajectory50 import check_judgement  # noqa: E402


def load(sid):
    packet = R.read(R.OUT / 'regrade_packets' / f'{sid}.json')
    proposals = R.read(R.OUT / 'match_proposals' / f'{sid}.json')
    mapping = R.read(R.OUT / 'evaluator_only/mapping' / f'{sid}.json')
    return packet, proposals, mapping


def proposal_view(proposals):
    """collapse the two independent passes into per-prediction candidate ids + notes"""
    view = {}
    for batch in proposals['batches']:
        for variant in ('first', 'second'):
            for row in batch.get(variant, []):
                entry = view.setdefault(row['prediction_index'], {'ids': set(), 'notes': [], 'spans': {}})
                for match in row['matches']:
                    entry['ids'].add(match['gold_event_id'])
                    entry['spans'].setdefault(match['gold_event_id'], []).append(
                        (variant, match['prediction_span'][:60], match['gold_span'][:60], match['reason'][:150]))
                if row.get('no_match_reason'):
                    entry['notes'].append((variant, row['no_match_reason'][:220]))
    return view


def show(sid, start=0, count=None):
    packet, proposals, mapping = load(sid)
    view = proposal_view(proposals)
    print(f"=== {sid}  unique_predictions={len(packet['predictions'])} gold={len(packet['gold'])} "
          f"rerun={mapping['input_impact']['requires_rerun']}")
    print('--- GOLD (repaired) ---')
    for g in packet['gold']:
        print(f"  {g['id']} {g['event_date']} [{g['category']}] {g['event'][:110]}")
    print('--- PREDICTIONS ---')
    items = packet['predictions'][start:start + count] if count else packet['predictions'][start:]
    for p in items:
        index = p['prediction_index']
        print(f"  [{index}] {p['event']}")
        entry = view.get(index, {})
        if entry.get('ids'):
            for gid, spans in sorted(entry['spans'].items()):
                for variant, pspan, gspan, reason in spans[:1]:
                    print(f"        cand {gid} ({variant}): 预测「{pspan}」↔ 事件「{gspan}」 :: {reason}")
        for variant, note in entry.get('notes', [])[:1]:
            print(f"        no-match ({variant}): {note}")
    return packet


def extract(packet, refs):
    docs = {d['document_id']: d for d in packet['source']['baseline_documents'] + packet['source']['documents']}
    out = []
    for ref in refs:
        document_id, marker = ref[0], ref[1]
        stop = ref[2] if len(ref) > 2 else None
        text = docs[document_id]['text']
        start = text.index(marker)
        if stop:
            quote = text[start:text.index(stop, start) + len(stop)]
        else:
            newline = text.find('\n', start)
            quote = text[start:newline if newline != -1 else len(text)]
        assert len(quote) <= 1000, (document_id, len(quote))
        out.append({'document_id': document_id, 'quote': quote})
    return out


def write(value, reviewer='execution_agent_unified_adjudication_not_doctor'):
    written = []
    for sid, decisions in value.items():
        packet, proposals, mapping = load(sid)
        rows = []
        for row in decisions['judgements']:
            entry = {'prediction_index': row['prediction_index'],
                     'classification': row['classification'],
                     'gold_event_ids': row.get('gold_event_ids', []),
                     'evidence': row.get('evidence', []),
                     'reason': row['reason']}
            if row.get('evidence_refs'):
                entry['evidence'] = extract(packet, row['evidence_refs'])
            elif entry['classification'] == 'MATCH' and not entry['evidence']:
                book = {g['id']: g for g in packet['gold']}
                quotes = []
                for gid in entry['gold_event_ids']:
                    for ref in book[gid]['evidence']:
                        if ref not in quotes and len(quotes) < 4:
                            quotes.append(ref)
                entry['evidence'] = quotes
            if row.get('evidence_refs'):
                entry['evidence'] = extract(packet, row['evidence_refs'])
            if entry['classification'] == 'CONTRADICTED' and not entry['evidence']:
                book = {g['id']: g for g in packet['gold']}
                quotes = []
                for gid in row.get('contradicted_by_gold', []):
                    for ref in book[gid]['evidence']:
                        if ref not in quotes and len(quotes) < 4:
                            quotes.append(ref)
                entry['evidence'] = quotes
            rows.append(entry)
        R.write(R.OUT / 'regrade_reviews' / f'{sid}.json',
                {'study_id': sid, 'packet_hash': R.digest(packet), 'status': 'READY',
                 'reviewer': reviewer, 'reason': decisions['reason'], 'issues': [],
                 'judgements': sorted(rows, key=lambda r: r['prediction_index'])})
        review = R.read(R.OUT / 'regrade_reviews' / f'{sid}.json')
        assert review['packet_hash'] == R.digest(packet)
        decisions_by_index = {r['prediction_index']: r for r in review['judgements']}
        assert set(decisions_by_index) == {p['prediction_index'] for p in packet['predictions']}, f'INDEX_COVERAGE {sid}'
        for row in review['judgements']:
            check_judgement(row, packet)
        written.append(sid)
    print(json.dumps({'written': written}, ensure_ascii=False))


def check_drafts(folder):
    problems = {}
    for path in sorted(Path(folder).glob('*.json')):
        sid = path.stem
        decisions = json.loads(path.read_text(encoding='utf-8'))
        packet, proposals, mapping = load(sid)
        rows = []
        for row in decisions['judgements']:
            entry = {'prediction_index': row['prediction_index'], 'classification': row['classification'],
                     'gold_event_ids': row.get('gold_event_ids', []), 'evidence': row.get('evidence', []),
                     'reason': row.get('reason', '')}
            try:
                if row.get('evidence_refs'):
                    entry['evidence'] = extract(packet, row['evidence_refs'])
                elif entry['classification'] == 'MATCH' and not entry['evidence']:
                    book = {g['id']: g for g in packet['gold']}
                    quotes = []
                    for gid in entry['gold_event_ids']:
                        for ref in book[gid]['evidence']:
                            if ref not in quotes and len(quotes) < 4:
                                quotes.append(ref)
                    entry['evidence'] = quotes
                elif entry['classification'] == 'CONTRADICTED' and not entry['evidence']:
                    book = {g['id']: g for g in packet['gold']}
                    quotes = []
                    for gid in row.get('contradicted_by_gold', []):
                        for ref in book[gid]['evidence']:
                            if ref not in quotes and len(quotes) < 4:
                                quotes.append(ref)
                    entry['evidence'] = quotes
            except Exception as exc:
                problems.setdefault(sid, []).append(f'index {row["prediction_index"]}: EVIDENCE_EXTRACT {exc}')
                continue
            rows.append(entry)
        indices = {p['prediction_index'] for p in packet['predictions']}
        given = {r['prediction_index'] for r in rows}
        if given != indices:
            problems.setdefault(sid, []).append(f'INDEX_COVERAGE missing={sorted(indices-given)[:6]} extra={sorted(given-indices)[:6]}')
        for row in rows:
            try:
                check_judgement(row, packet)
            except Exception as exc:
                problems.setdefault(sid, []).append(f'index {row["prediction_index"]}: {exc}')
    for sid in sorted(problems):
        print(sid, problems[sid][:6])
    print(json.dumps({'drafts': len(list(Path(folder).glob('*.json'))), 'with_problems': len(problems)},
                     ensure_ascii=False))


def review_matches(folder, only=None):
    """Print every MATCH a draft proposes, with the texts needed to confirm or reject it."""
    for path in sorted(Path(folder).glob('*.json')):
        sid = path.stem
        if only and sid not in only:
            continue
        decisions = json.loads(path.read_text(encoding='utf-8'))
        packet, proposals, mapping = load(sid)
        book = {g['id']: g for g in packet['gold']}
        preds = {p['prediction_index']: p['event'] for p in packet['predictions']}
        for row in decisions['judgements']:
            if row['classification'] != 'MATCH':
                continue
            index = row['prediction_index']
            gids = row.get('gold_event_ids', [])
            targets = ' || '.join(f"{gid} {book[gid]['event_date']} [{book[gid]['category']}] {book[gid]['event'][:80]}"
                                  for gid in gids if gid in book)
            print(f"{sid}[{index}] 预测：{preds[index][:95]}")
            print(f"        → {targets}")
            print(f"        依据：{row.get('reason','')[:110]}")


def promote(folder, overrides_path, reviewer='execution_agent_unified_adjudication_not_doctor'):
    """Copy drafts into regrade_reviews after applying the lead reviewer's overrides."""
    overrides = json.loads(Path(overrides_path).read_text(encoding='utf-8')) if overrides_path else {}
    written, changed = [], []
    for path in sorted(Path(folder).glob('*.json')):
        sid = path.stem
        decisions = json.loads(path.read_text(encoding='utf-8'))
        packets = load(sid)[0]
        rows = {r['prediction_index']: dict(r) for r in decisions['judgements']}
        for key, replacement in overrides.get(sid, {}).items():
            index = int(key)
            assert index in rows, f'OVERRIDE_UNKNOWN_INDEX {sid} {index}'
            rows[index] = {**replacement, 'prediction_index': index}
            changed.append(f'{sid}[{index}]')
        value = {'reason': decisions['reason'] + ('｜主审修订：' + '、'.join(
                     f'[{k}] {v.get("override_note", "按统一口径改判")}' for k, v in overrides.get(sid, {}).items())
                     if overrides.get(sid) else ''),
                 'judgements': [rows[i] for i in sorted(rows)]}
        write({sid: value}, reviewer)
        written.append(sid)
    print(json.dumps({'promoted': len(written), 'changed': changed}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['show', 'write', 'check-drafts', 'review-matches', 'promote'])
    parser.add_argument('sids', nargs='*')
    parser.add_argument('--start', type=int, default=0)
    parser.add_argument('--count', type=int)
    parser.add_argument('--decisions', type=Path)
    parser.add_argument('--overrides', type=Path)
    args = parser.parse_args()
    if args.action == 'review-matches':
        review_matches(args.decisions, set(args.sids) or None)
    elif args.action == 'promote':
        promote(args.decisions, args.overrides)
    elif args.action == 'check-drafts':
        check_drafts(args.decisions)
    elif args.action == 'show':
        for sid in args.sids:
            show(sid, args.start, args.count)
    else:
        write(json.loads(args.decisions.read_text(encoding='utf-8')))


if __name__ == '__main__':
    main()
