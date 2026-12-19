"""V3 adjudication workbench: one decision per unique prediction per patient.

Adds match_scope so a process/treatment match can never be presented as
"the model predicted the new diagnosis".
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import repair_trajectory50 as R  # noqa: E402
from reaudit_trajectory50 import check_judgement  # noqa: E402

V3 = ROOT / 'data/experiments/trajectory50_v3_20261013'
SCOPES = ('core_event', 'diagnosis_confirmed', 'process_only')


def load(sid):
    packet = R.read(V3 / 'regrade_packets' / f'{sid}.json')
    proposals = R.read(V3 / 'match_proposals' / f'{sid}.json')
    mapping = R.read(V3 / 'evaluator_only/mapping' / f'{sid}.json')
    return packet, proposals, mapping


def proposal_view(proposals):
    view = {}
    for batch in proposals['batches']:
        for variant in ('first', 'second'):
            for row in batch.get(variant, []):
                entry = view.setdefault(row['prediction_index'], {'spans': {}, 'notes': []})
                for match in row['matches']:
                    entry['spans'].setdefault(match['gold_event_id'], []).append(
                        (variant, match['prediction_span'][:70], match['gold_span'][:70], match['reason'][:150]))
                if row.get('no_match_reason'):
                    entry['notes'].append((variant, row['no_match_reason'][:200]))
    return view


def show(sid, start=0, count=None):
    packet, proposals, mapping = load(sid)
    view = proposal_view(proposals)
    print(f"=== {sid} unique_predictions={len(packet['predictions'])} gold={len(packet['gold'])} "
          f"answer_source={mapping['input_impact']['answer_source']}")
    print('--- GOLD ---')
    for g in packet['gold']:
        print(f"  {g['id']} {g['event_date']} [{g['category']}] {g['event'][:105]}")
    print('--- PREDICTIONS ---')
    items = packet['predictions'][start:start + count] if count else packet['predictions'][start:]
    for p in items:
        index = p['prediction_index']
        print(f"  [{index}] {p['event']}")
        entry = view.get(index, {})
        for gid, spans in sorted(entry.get('spans', {}).items()):
            for variant, pspan, gspan, reason in spans[:1]:
                print(f"        cand {gid} ({variant}): 预测「{pspan}」↔ 事件「{gspan}」 :: {reason}")
        for variant, note in entry.get('notes', [])[:1]:
            print(f"        no-match ({variant}): {note}")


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


def build_rows(packet, decisions):
    book = {g['id']: g for g in packet['gold']}
    rows = []
    for row in decisions:
        entry = {'prediction_index': row['prediction_index'], 'classification': row['classification'],
                 'gold_event_ids': row.get('gold_event_ids', []), 'evidence': row.get('evidence', []),
                 'reason': row['reason']}
        if row.get('match_scope'):
            entry['match_scope'] = row['match_scope']
        try:
            if row.get('evidence_refs'):
                entry['evidence'] = extract(packet, row['evidence_refs'])
            elif entry['classification'] == 'MATCH' and not entry['evidence']:
                quotes = []
                for gid in entry['gold_event_ids']:
                    for ref in book[gid]['evidence']:
                        if ref not in quotes and len(quotes) < 4:
                            quotes.append(ref)
                entry['evidence'] = quotes
            elif entry['classification'] == 'CONTRADICTED' and not entry['evidence']:
                quotes = []
                for gid in row.get('contradicted_by_gold', []):
                    for ref in book[gid]['evidence']:
                        if ref not in quotes and len(quotes) < 4:
                            quotes.append(ref)
                entry['evidence'] = quotes
        except Exception as exc:
            raise AssertionError(f'{row["prediction_index"]}: EVIDENCE_EXTRACT {exc}')
        if entry['classification'] == 'MATCH':
            assert entry.get('match_scope') in SCOPES, f'MATCH_SCOPE_REQUIRED idx {row["prediction_index"]}'
            if entry['match_scope'] == 'diagnosis_confirmed':
                assert any(book[g]['category'] == 'diagnosis' for g in entry['gold_event_ids']), \
                    f'DIAGNOSIS_SCOPE_WITHOUT_DIAGNOSIS_GOLD idx {row["prediction_index"]}'
        rows.append(entry)
    return rows


def checked(sid, decisions):
    packet, _p, _m = load(sid)
    rows = build_rows(packet, decisions)
    indices = {p['prediction_index'] for p in packet['predictions']}
    given = {r['prediction_index'] for r in rows}
    if given != indices:
        raise AssertionError(f'{sid}: INDEX_COVERAGE missing={sorted(indices - given)[:6]} extra={sorted(given - indices)[:6]}')
    for row in rows:
        check_judgement(row, packet)
    return packet, rows


def check_drafts(folder):
    problems = {}
    for path in sorted(Path(folder).glob('*.json')):
        sid = path.stem
        try:
            checked(sid, json.loads(path.read_text(encoding='utf-8'))['judgements'])
        except Exception as exc:
            problems.setdefault(sid, []).append(str(exc)[:200])
    for sid in sorted(problems):
        print(sid, problems[sid][:4])
    print(json.dumps({'drafts': len(list(Path(folder).glob('*.json'))), 'with_problems': len(problems)},
                     ensure_ascii=False))


def promote(folder, overrides_path, reviewer='execution_agent_unified_adjudication_not_doctor'):
    overrides = json.loads(Path(overrides_path).read_text(encoding='utf-8')) if overrides_path else {}
    written, changed = [], []
    for path in sorted(Path(folder).glob('*.json')):
        sid = path.stem
        decisions = json.loads(path.read_text(encoding='utf-8'))
        by_index = {r['prediction_index']: dict(r) for r in decisions['judgements']}
        for key, replacement in overrides.get(sid, {}).items():
            index = int(key)
            assert index in by_index, f'OVERRIDE_UNKNOWN_INDEX {sid} {index}'
            by_index[index] = {**replacement, 'prediction_index': index}
            changed.append(f'{sid}[{index}]')
        packet, rows = checked(sid, [by_index[i] for i in sorted(by_index)])
        note = decisions['reason']
        if overrides.get(sid):
            note += '｜主审修订：' + '、'.join(f'[{k}] {v.get("override_note", "按统一口径改判")}'
                                            for k, v in overrides[sid].items())
        R.write(V3 / 'regrade_reviews' / f'{sid}.json',
                {'study_id': sid, 'packet_hash': R.digest(packet), 'status': 'READY', 'reviewer': reviewer,
                 'reason': note, 'issues': [], 'judgements': rows})
        written.append(sid)
    print(json.dumps({'promoted': len(written), 'changed': changed}, ensure_ascii=False))


def review_matches(folder, only=None, diagnosis_only=False):
    for path in sorted(Path(folder).glob('*.json')):
        sid = path.stem
        if only and sid not in only:
            continue
        decisions = json.loads(path.read_text(encoding='utf-8'))
        packet, _p, _m = load(sid)
        book = {g['id']: g for g in packet['gold']}
        preds = {p['prediction_index']: p['event'] for p in packet['predictions']}
        for row in decisions['judgements']:
            if row['classification'] != 'MATCH':
                continue
            gids = row.get('gold_event_ids', [])
            if diagnosis_only and not any(book[g]['category'] == 'diagnosis' for g in gids if g in book):
                continue
            targets = ' || '.join(f"{g} {book[g]['event_date']} [{book[g]['category']}] {book[g]['event'][:75]}"
                                  for g in gids if g in book)
            print(f"{sid}[{row['prediction_index']}] scope={row.get('match_scope')} 预测：{preds[row['prediction_index']][:90]}")
            print(f"        → {targets}")
            print(f"        依据：{row.get('reason','')[:105]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['show', 'check-drafts', 'promote', 'review-matches', 'review-diagnosis'])
    parser.add_argument('sids', nargs='*')
    parser.add_argument('--start', type=int, default=0)
    parser.add_argument('--count', type=int)
    parser.add_argument('--decisions', type=Path)
    parser.add_argument('--overrides', type=Path)
    args = parser.parse_args()
    if args.action == 'show':
        for sid in args.sids:
            show(sid, args.start, args.count)
    elif args.action == 'check-drafts':
        check_drafts(args.decisions)
    elif args.action == 'promote':
        promote(args.decisions, args.overrides)
    else:
        review_matches(args.decisions, set(args.sids) or None, args.action == 'review-diagnosis')


if __name__ == '__main__':
    main()
