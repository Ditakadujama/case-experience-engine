"""Review workbench and source-label writer for the 50-patient trajectory run.

`packets` renders one readable packet per patient (baseline + complete hidden
record + auxiliary candidates). `write` turns the reviewer's decisions in
trajectory50_review_specs.py into frozen gold labels, extracting every quote
verbatim from the original document text.
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_trajectory50_experiment as r50

OUT = r50.OUT
read = r50.read
write = r50.write


def dedupe_block(documents, seen, keep_short=False, full_tail=0):
    """Same content, fewer repeats.

    For documents far from the cutoff we additionally drop short form-field
    fragments; the documents nearest the cutoff and the whole follow-up record
    are shown unchanged so the reviewer still sees the narrative.
    """
    import re
    output = []
    tail = set(range(max(0, len(documents) - full_tail), len(documents))) if full_tail else set()
    for position, d in enumerate(documents):
        short_ok = keep_short or position in tail
        pieces = []
        for sentence in re.split(r'(?<=[。；])|\n', d['text']):
            sentence = sentence.strip()
            if not sentence:
                continue
            if not short_ok and len(sentence) < 18:
                continue
            if sentence in seen:
                pieces.append('[重复内容已省略]')
                continue
            seen.add(sentence)
            pieces.append(sentence)
        output.append({**d, 'text': '\n'.join(pieces)})
    return output


def timeline(source, key='documents'):
    lines = []
    for d in sorted(source[key], key=lambda x: x['document_time']):
        head = ' '.join(d['text'].split())[:110]
        lines.append(f"  {d['document_id']} {d['document_time'][:16]} {d['title']} | {head}")
    return lines


def candidate_lines(folder, sid, label):
    path = OUT / 'evaluator_only' / folder / f'{sid}.json'
    lines = []
    if not path.exists():
        return [f"({label}: MISSING)"]
    value = read(path)
    for row in value.get('batches', []):
        for e in row.get('events', []):
            lines.append(json.dumps({'pass': label, 'batch': row['index'], 'event': e['event'],
                                     'category': e['category'], 'event_date': e['event_date'],
                                     'baseline_difference': e['baseline_difference'],
                                     'evidence_documents': sorted({r['document_id'] for r in e['evidence']})},
                                    ensure_ascii=False))
    for gap in value.get('annotation_gaps', []):
        lines.append(json.dumps({'pass': label, 'annotation_gap': gap}, ensure_ascii=False))
    return lines


def packet(sid):
    """Adjudication packet: complete hidden timeline, both candidate passes, on-demand documents.

    Full document text is retrieved with `one` / `doc` so the reviewer reads exactly
    the passages that decide each label instead of re-reading every record end to end.
    """
    source = read(OUT / 'evaluator_only/source' / f'{sid}.json')
    lines = []
    add = lines.append
    add(f"=== {sid} ===")
    add(f"anchor_time={source['anchor_time']}  observation_end={source['observation_end']}")
    add(f"source_rows={source['source_rows']}  document_days={source['document_day_count']}  "
        f"max_day_gap={source['max_document_day_gap']}  terminal_document={source['terminal_document_id']}  "
        f"terminal_is_discharge={source['terminal_is_discharge_record']}")
    add(f"discharge_record_dates={source['discharge_record_dates']}  "
        f"late_admission_documents_after_first_discharge={source['late_admission_documents_after_first_discharge']}")
    add(f"scope={source['scope']}")
    add('')
    add(f"--- BASELINE TIMELINE ({len(source['baseline_documents'])} documents visible at cutoff) ---")
    lines.extend(timeline(source, 'baseline_documents'))
    add('')
    add(f"--- HIDDEN TIMELINE ({len(source['documents'])} documents, complete follow-up record) ---")
    lines.extend(timeline(source, 'documents'))
    add('')
    add('--- CANDIDATE PASS A (auxiliary, never a label by itself) ---')
    lines.extend(candidate_lines('annotations', sid, 'A'))
    add('')
    add('--- CANDIDATE PASS B (recall-oriented second extraction) ---')
    lines.extend(candidate_lines('annotations_b', sid, 'B'))
    return '\n'.join(lines)


def document(sid, document_id):
    source = read(OUT / 'evaluator_only/source' / f'{sid}.json')
    docs = {d['document_id']: d for d in source['baseline_documents'] + source['documents']}
    assert document_id in docs, f'UNKNOWN_DOCUMENT {document_id}'
    d = docs[document_id]
    scope = 'baseline' if d in source['baseline_documents'] else 'hidden'
    return f"[{document_id} {d['document_time']} {d['title']} ({scope})]\n{d['text']}"


def render(action='packets', sids=None, out_dir=None):
    state = read(OUT / 'admission.json')
    cohort = r50.cohort(state, r50.freeze_inputs())
    target = Path(out_dir) if out_dir else OUT / 'review_packets'
    target.mkdir(parents=True, exist_ok=True)
    for sid in (sids or cohort):
        path = target / f'{sid}.txt'
        write_text = packet(sid)
        path.write_text(write_text, encoding='utf-8')
        print('PACKET', sid, len(write_text), flush=True)


def quote(sid, document_id, marker, stop=None):
    source = read(OUT / 'evaluator_only/source' / f'{sid}.json')
    docs = {d['document_id']: d for d in source['baseline_documents'] + source['documents']}
    assert document_id in docs, (sid, document_id, 'UNKNOWN_DOCUMENT')
    text = docs[document_id]['text']
    start = text.index(marker)
    if stop is not None:
        end = text.index(stop, start) + len(stop)
    else:
        newline = text.find('\n', start)
        end = newline if newline != -1 else len(text)
    value = text[start:end]
    assert len(value) <= 1000, (sid, document_id, len(value), 'QUOTE_TOO_LONG')
    return {'document_id': document_id, 'quote': value}


def load_specs(folder=None):
    folder = Path(folder) if folder else OUT / 'review_specs'
    merged = {}
    for path in sorted(folder.glob('*.json')):
        value = json.loads(path.read_text(encoding='utf-8'))
        for sid, spec in value.items():
            assert sid not in merged, f'DUPLICATE_SPEC {sid}'
            spec['_spec_file'] = path.name
            merged[sid] = spec
    return merged


def build(specs=None, dry_run=False, allow_partial=True, only=None):
    specs = specs if specs is not None else load_specs()
    if only:
        specs = {sid: spec for sid, spec in specs.items() if sid in set(only)}
    state = read(OUT / 'admission.json')
    cohort = r50.cohort(state, r50.freeze_inputs())
    report = []
    for sid in cohort:
        if sid not in specs:
            if allow_partial:
                continue
            raise ValueError(f'MISSING_SPEC {sid}')
        spec = specs[sid]
        source = read(OUT / 'evaluator_only' / 'source' / f'{sid}.json')
        events = []
        for number, item in enumerate(spec['events'], 1):
            refs = [quote(sid, *r) for r in item['refs']]
            events.append({'id': f'{sid}_G{number:02d}', 'event': item['event'], 'category': item['category'],
                           'event_date': item['event_date'], 'baseline_difference': item['baseline_difference'],
                           'evidence': refs})
        value = {'study_id': sid, 'stage': 'source_only_before_predictions',
                 'reviewer': 'execution_agent_not_doctor', 'source_hash': r50.digest(source),
                 'annotation_sha256': r50.sha(OUT / 'evaluator_only/annotations' / f'{sid}.json'),
                 'events': events, 'review_notes': spec.get('notes', []),
                 'diagnostic_increment': spec.get('increment', ''),
                 'episode_review': ('同一编号的连续本院观测段；源表每日一行累计记录，重复正文只计一次。'
                                    '末段转院/出院只表示本院观察终止，不外推外院结局。'),
                 'spec_file': spec.get('_spec_file'),
                 'reviewed_at': datetime.now().astimezone().isoformat()}
        for event in events:
            r50.pilot.GoldEvent.model_validate({k: v for k, v in event.items() if k != 'id'})
            r50.pilot.verify_citations(event['evidence'], source['documents'])
            assert source['anchor_time'][:10] < event['event_date'] <= source['observation_end'][:10], (sid, event['id'])
        if not dry_run:
            write(OUT / 'evaluator_only/reviews' / f'{sid}.json', value)
        report.append((sid, len(events)))
    print(json.dumps({'cohort': len(cohort), 'written': len(report), 'events': sum(r[1] for r in report),
                      'missing': [sid for sid in cohort if sid not in specs],
                      'patients': [r[0] for r in report]}, ensure_ascii=False))


def show(only=None):
    state = read(OUT / 'admission.json')
    cohort = r50.cohort(state, r50.freeze_inputs())
    total = 0
    for sid in cohort:
        if only and sid not in set(only):
            continue
        review = read(OUT / 'evaluator_only/reviews' / f'{sid}.json')
        source = read(OUT / 'evaluator_only/source' / f'{sid}.json')
        print(f"### {sid}  anchor={source['anchor_time'][:10]}  end={source['observation_end'][:10]}  "
              f"events={len(review['events'])}  ceiling={min(5, len(review['events'])) / max(1, len(review['events'])):.2f}")
        for e in review['events']:
            quote = e['evidence'][0]['quote'][:110].replace('\n', ' ')
            print(f"  {e['id']} {e['event_date']} [{e['category']}] {e['event']}")
            print(f"      why: {e['baseline_difference'][:150]}")
            print(f"      ev:  {e['evidence'][0]['document_id']}: {quote}")
        print(f"  increment: {review['diagnostic_increment'][:220]}")
        total += len(review['events'])
    print('TOTAL_EVENTS', total)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['packets', 'one', 'write', 'doc', 'show'])
    parser.add_argument('sids', nargs='*')
    args = parser.parse_args()
    if args.action == 'packets':
        render('packets', args.sids or None)
    elif args.action == 'one':
        print(packet(args.sids[0]))
    elif args.action == 'doc':
        print(document(args.sids[0], args.sids[1]))
    elif args.action == 'show':
        show(args.sids or None)
    else:
        build(only=args.sids or None)


if __name__ == '__main__':
    main()
