"""Check a multi-day experience claim against the original notes of every day it cites.

`audit_citation_date_binding.py` binds a unit to its first event day only, which is
right for pinning the date but undercounts values that the claim attributes to later
days. Here the unit's own event dates establish the day list, "第N天" and absolute
dates in the text map onto it, and each number/unit pair is looked up in that day's
linked original fields.
"""
import argparse
from collections import Counter
import json
import re
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_citation_date_binding import CITE, Source, read  # noqa: E402

QUANTITY = re.compile(
    r'(?<![\d.])(\d+(?:\.\d+)?)\s*'
    r'(mg/L|g/L|mg/dL|g/dL|mmol/L|μmol/L|umol/L|U/L|ng/mL|μg/L|ug/L|pg/mL|mmHg|'
    r'℃|°C|次/分|×10\^?9/L|×10\^?12/L|%|mL|ml|L/min|μg/kg/min|ug/kg/min|mg/h|U/min)')
DAY_PHRASE = re.compile(r'第\s*(\d+)\s*天')
FULL_DATE = re.compile(r'(20\d{2}-\d{2}-\d{2})')
SENTENCE = re.compile(r'[^。；\n]+[。；\n]?')


def normalize(text):
    return (text.replace('μ', 'u').replace('µ', 'u').replace('°', '')
            .replace(' ', '').replace('　', '').lower())


def day_list(unit):
    return sorted({event['occurred_at'][:10] for event in unit['events']})


def attribute(text, days):
    """Yield (segment, day) pairs; a day carries across segments until the next phrase.

    A single sentence can list values for several days ("第1天8.87、第2天9.35、第3天10.73"),
    so segments are split at commas and enumeration marks and the running day is updated
    as each "第N天" or absolute date appears.
    """
    current = days[0] if days else None
    for segment in re.split(r'[，,、；。\n]', text):
        if not segment.strip():
            continue
        absolute = FULL_DATE.search(segment)
        phrase = DAY_PHRASE.search(segment)
        if absolute and absolute[1] in days:
            current = absolute[1]
        elif phrase and days:
            index = int(phrase[1]) - 1
            if 0 <= index < len(days):
                current = days[index]
        yield segment, current


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--case')
    parser.add_argument('--env', type=Path, default=Path('/data/case-experience-engine/.env'))
    args = parser.parse_args()
    answer_path, = list(args.run.glob('LQ*_AUTO/answer.private.json'))
    answer = read(answer_path)
    trace = args.run / 'traces' / answer['trace_id']
    final = read(trace / '13_final_answer.json')
    bundle = read(trace / '10_final_input.json')['CASE_EXPERIENCE']
    units = {unit['id']: unit for unit in bundle['case_evidence_units']}
    cited = list(dict.fromkeys(
        f'{case}/{group}/{index}' for case, group, index in CITE.findall(final['answer'])))
    if args.case:
        cited = [identifier for identifier in cited if identifier.startswith(args.case + '/')]
    source = Source(args.env)
    cache = {}
    def originals(case_id, day):
        key = (case_id, day)
        if key not in cache:
            documents, ids = source.same_day_originals(case_id, day)
            cache[key] = (normalize('\n'.join(document['text'] for document in documents)), ids)
        return cache[key]
    rows = []
    for identifier in cited:
        unit = units.get(identifier)
        if not unit:
            rows.append({'unit_id': identifier, 'status': 'MISSING_FROM_BUNDLE'})
            continue
        days = day_list(unit)
        items = []
        for sentence, day in attribute(unit['text'], days):
            if not day:
                continue
            blob, ids = originals(unit['case_id'], day)
            for value, unit_text in QUANTITY.findall(sentence):
                found = normalize(value + unit_text) in blob
                items.append({'day': day, 'value': value, 'unit': unit_text,
                              'found': found, 'sentence': sentence[:120]})
        total = len(items)
        found = sum(1 for item in items if item['found'])
        per_day = {}
        for item in items:
            bucket = per_day.setdefault(item['day'], {'total': 0, 'found': 0})
            bucket['total'] += 1
            bucket['found'] += item['found']
        rows.append({'unit_id': identifier, 'case_id': unit['case_id'], 'days': days,
                     'claimed_days_without_original': [day for day in days
                                                       if not originals(unit['case_id'], day)[0]],
                     'items_total': total, 'items_found': found, 'per_day': per_day,
                     'missing': [f"{item['value']}{item['unit']}@{item['day']}"
                                 for item in items if not item['found']],
                     'verdict': ('NO_QUANTITY' if not total else
                                 'ALL_FOUND' if found == total else
                                 'PARTIAL' if found else 'NONE_FOUND')})
    counts = Counter(row.get('verdict') for row in rows)
    report = {'status': 'FINISHED', 'run': str(args.run), 'mode': 'multi_day_claims',
              'audited_case': args.case, 'cited_units': cited, 'verdicts': dict(counts),
              'units': rows,
              'scope': ('deterministic lookup of every number/unit pair in the original fields of '
                        'the day the sentence attributes it to; no semantic judgement')}
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'verdicts': report['verdicts'],
                      'units': [{k: row[k] for k in ('unit_id', 'items_found', 'items_total', 'verdict')}
                                for row in rows]}, ensure_ascii=False))


if __name__ == '__main__':
    main()
