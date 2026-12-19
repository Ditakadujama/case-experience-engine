"""Inspect frozen logged payloads for retained historical input evidence.

Only aggregate evidence leaves the authorized server. Literal text overlap is
not a version binding or proof of first clinical availability.
"""
import ast
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re


def read(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def structured(text):
    stripped=text.strip()
    if not stripped:
        return 'EMPTY',None
    if len(stripped)>2_000_000:
        return 'TOO_LARGE',None
    try:
        return 'JSON',json.loads(stripped)
    except (ValueError,RecursionError):
        pass
    fence=re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```',stripped,re.DOTALL|re.I)
    if fence:
        try:
            return 'FENCED_JSON',json.loads(fence.group(1))
        except (ValueError,RecursionError):
            pass
    if stripped[0] in '{[(':
        try:
            value=ast.literal_eval(stripped)
            if isinstance(value,(dict,list,tuple)):
                return 'PYTHON_LITERAL',value
        except (ValueError,SyntaxError,TypeError,RecursionError,MemoryError):
            pass
    return 'TEXT',None


def inspect_structure(value):
    markers=set()
    texts=[]
    pending=[value]
    recognized={'messages','role','content','CURRENT_PATIENT','USER_REQUEST','FIXED_KNOWLEDGE',
                'source_id','source_version','available_time','snapshot_time','query_anchor_time',
                'record_time','event_time','source_metadata','patient_summary','recent_course'}
    while pending:
        item=pending.pop()
        if isinstance(item,dict):
            markers.update(recognized.intersection(item))
            pending.extend(item.values())
        elif isinstance(item,(list,tuple)):
            pending.extend(item)
        elif isinstance(item,str):
            texts.append(item)
    return markers,texts


def normalized(text):
    return re.sub(r'\s+','',text)


def main():
    os.umask(0o077)
    root=Path(OUTPUT)
    root.mkdir(mode=0o700,exist_ok=False)
    base=root.parent
    payload_root=base/'logged-question-payload-inventory-v1'
    calendar=base/'logged-question-calendar-v1'
    corpus=base/'logged-question-candidates-v1'
    paths={'payloads':payload_root/'source_payloads.private.json',
           'snapshots':calendar/'summary_snapshots.private.json',
           'questions':corpus/'questions.private.json'}
    hashes={key:sha(path) for key,path in paths.items()}
    assert hashes['payloads']==read(payload_root/'summary.json')['private_payload_sha256']
    assert hashes['snapshots']==read(calendar/'summary.json')['summary_snapshots_sha256']
    assert hashes['questions']==read(corpus/'summary.json')['private_corpus_sha256']
    assert hashes['questions']==read(calendar/'summary.json')['source_questions_sha256']
    questions={str(item['source_row']['id']):item for item in read(paths['questions'])}
    snapshots={item['patient_id']:item['row'] for item in read(paths['snapshots']).values()}
    rows=read(paths['payloads'])
    assert len(rows)==len(questions)==300 and len({str(row['id']) for row in rows})==300
    fields=('post_transfer_condition','transfer_exam_results','transfer_before_or_reason')
    formats=Counter()
    relations=Counter()
    structural_markers=Counter()
    evidence=Counter()
    details=[]
    for row in rows:
        entry=questions[str(row['id'])]
        source=entry['source_row']
        assert all(str(row[key])==str(source[key]) for key in ('id','patient_id','create_time','question'))
        message=row['message'] or ''
        assert isinstance(message,str)
        format_name,value=structured(message)
        formats[format_name]+=1
        markers,texts=inspect_structure(value)
        structural_markers.update(markers)
        question=normalized(row['question'])
        raw=normalized(message)
        relation=('EMPTY' if not raw else 'QUESTION_ONLY' if raw==question else
                  'CONTAINS_QUESTION' if question and question in raw else 'OTHER_TEXT')
        relations[relation]+=1
        # Exclude literal repeats already inside the logged question from added context counts.
        searchable=[raw]+[normalized(text) for text in texts]
        snapshot=snapshots.get(row['patient_id'],{})
        matches={}
        for field in fields:
            source_text=snapshot.get(field) or ''
            normalized_field=normalized(source_text)
            if len(normalized_field)>=32 and normalized_field not in question and any(normalized_field in text for text in searchable):
                matches[field]='COMPLETE_FIELD'
                continue
            lines={normalized(line) for line in source_text.splitlines()}
            if any(len(line)>=32 and line not in question and any(line in text for text in searchable) for line in lines):
                matches[field]='LITERAL_LINE'
        evidence['messages_with_summary_overlap']+=bool(matches)
        evidence['messages_with_complete_summary_field']+=('COMPLETE_FIELD' in matches.values())
        evidence['messages_with_source_and_availability_keys']+=bool(
            {'source_id','source_version','available_time'}<=markers)
        details.append({'sample':entry['sample'],'message_format':format_name,'question_relation':relation,
                        'known_structure_keys':sorted(markers),'summary_overlap':matches})
    assert hashes=={key:sha(path) for key,path in paths.items()}
    private=root/'details.private.json'
    private.write_text(json.dumps(details,indent=2)+'\n')
    report={'status':'VERIFIED','rows':len(rows),'message_formats':dict(formats),'question_relations':dict(relations),
            'known_structure_key_counts':dict(structural_markers),'evidence_counts':dict(evidence),
            'source_sha256':hashes,'details_sha256':sha(private),'historical_availability_verified':False,
            'model_calls':False,'live_database_reads':False,'scope':'saved message fields and literal overlap with frozen cumulative summaries'}
    (root/'summary.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))


if __name__=='__main__':
    main()
