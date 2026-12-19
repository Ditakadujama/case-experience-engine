"""Lossless source tables for offline research controls.

All clinical text stays readable. Repeated source metadata, timestamps and
overlapping quoted intervals are shared, never summarized or selected away.
"""
from copy import deepcopy
import json
from os.path import commonprefix

FORMAT='source-interval-table-v3'
SCHEMA={
    'id':'Full ID = case.id_prefix + case.identifiers[index]. All table indices are zero-based.',
    'tables':'Time and event metadata indices refer to packet.times and packet.event_metadata. Group.metadata_index refers to packet.source_metadata. Indices are not chronology.',
    'event_columns':['event_id_index','time_index','metadata_index','source_id_indices','text','treatment_id_index_or_null'],
    'text':'{"source":index} uses that exact source quote; {"text":text} is literal event text.',
    'source_columns':['group_index','block_index','original_start','original_end'],
    'source_quote':'case.sources is indexed by identifier index. Slice block.text at Unicode character offsets original_start/end minus block.start; a block with null start is used in full.',
    'scope':'case metadata and event lists retain the original past/future roles. Shared source blocks contain only text covered by these references.',
}


def _intern(items,indices,value):
    key=json.dumps(value,sort_keys=True,ensure_ascii=False)
    if key not in indices:
        indices[key]=len(items);items.append(deepcopy(value))
    return indices[key]


def pack_records(records):
    packed=[];times=[];time_indices={};event_metadata=[];metadata_indices={}
    source_metadata=[];source_metadata_indices={}
    for record in records:
        fields=[name for name in ['past','future'] if name in record]
        events=[event for name in fields for event in record[name]]
        identifiers=[event['event_id'] for event in events]
        identifiers.extend(ref['source_id'] for event in events for ref in event['source_refs'])
        identifiers.extend(event['treatment_ref'] for event in events if event['treatment_ref'] is not None)
        prefix=commonprefix(identifiers) if identifiers else ''
        prefix=prefix.rsplit('_',1)[0]+'_' if '_' in prefix else ''
        identifiers=list(dict.fromkeys(identifiers))
        identifier_indices={identifier:index for index,identifier in enumerate(identifiers)}
        def short(identifier):
            assert identifier.startswith(prefix)
            return identifier_indices[identifier]
        references={}
        for event in events:
            for ref in event['source_refs']:
                alias=short(ref['source_id'])
                if alias in references and references[alias]!=ref:
                    raise ValueError('同一来源编号对应不同内容，不能压缩为唯一引用')
                references[alias]=ref
        groups=[];group_indices={};group_refs={}
        for alias,ref in references.items():
            ref_metadata={key:value for key,value in ref.items() if key not in {'source_id','quote','source_start','source_end'}}
            group=_intern(groups,group_indices,ref_metadata)
            group_refs.setdefault(group,[]).append((alias,ref))
        source_groups=[{'metadata_index':_intern(source_metadata,source_metadata_indices,value),'blocks':[]} for value in groups]
        source_rows={}
        for group,refs in group_refs.items():
            blocks=source_groups[group]['blocks']
            known=[];unbounded=[]
            for alias,ref in refs:
                start,end=ref['source_start'],ref['source_end']
                if (type(start) is int and type(end) is int and start>=0 and end-start==len(ref['quote'])):
                    known.append((alias,ref))
                else:unbounded.append((alias,ref))
            for alias,ref in sorted(known,key=lambda item:(item[1]['source_start'],item[1]['source_end'],item[0])):
                start,end=ref['source_start'],ref['source_end'];quote=ref['quote']
                if blocks and start<=blocks[-1]['start']+len(blocks[-1]['text']):
                    block=blocks[-1];previous_end=block['start']+len(block['text'])
                    overlap=min(previous_end,end)-start
                    if block['text'][start-block['start']:start-block['start']+overlap]!=quote[:overlap]:
                        raise ValueError('同版本原文的重叠引用不一致，不能合并')
                    if end>previous_end:block['text']+=quote[overlap:]
                else:
                    blocks.append({'start':start,'text':quote})
                source_rows[alias]=[group,len(blocks)-1,start,end]
            for alias,ref in unbounded:
                blocks.append({'start':None,'text':ref['quote']})
                source_rows[alias]=[group,len(blocks)-1,ref['source_start'],ref['source_end']]
        rows={}
        for name in fields:
            rows[name]=[]
            for event in record[name]:
                source_ids=[short(ref['source_id']) for ref in event['source_refs']]
                same=next((short(ref['source_id']) for ref in event['source_refs'] if ref['quote']==event['text']),None)
                text={'source':same} if same is not None else {'text':event['text']}
                meta={key:value for key,value in event.items() if key not in {
                    'event_id','occurred_at','text','source_refs','treatment_ref'}}
                rows[name].append([short(event['event_id']),_intern(times,time_indices,event['occurred_at']),
                    _intern(event_metadata,metadata_indices,meta),source_ids,text,
                    short(event['treatment_ref']) if event['treatment_ref'] is not None else None])
        packed.append({'case':deepcopy({key:value for key,value in record.items() if key not in {'past','future'}}),
            'id_prefix':prefix,'identifiers':[identifier[len(prefix):] for identifier in identifiers],
            'source_groups':source_groups,'sources':[source_rows.get(i) for i in range(len(identifiers))],**rows})
    result={'format':FORMAT,'schema':deepcopy(SCHEMA),'times':times,'event_metadata':event_metadata,
            'source_metadata':source_metadata,'cases':packed}
    if unpack_records(result)!=records:raise ValueError('研究输入无法逐项还原，拒绝使用压缩结果')
    return result


def unpack_records(packet):
    if packet.get('format')!=FORMAT:raise ValueError('未知研究输入格式')
    records=[]
    for case in packet['cases']:
        prefix=case['id_prefix']
        def identifier(index):return prefix+case['identifiers'][index]
        def source(alias):
            group,index,start,end=case['sources'][alias]
            owner=case['source_groups'][group];block=owner['blocks'][index]
            quote=block['text'] if block['start'] is None else block['text'][start-block['start']:end-block['start']]
            return {**deepcopy(packet['source_metadata'][owner['metadata_index']]),'source_id':identifier(alias),
                    'source_start':start,'source_end':end,'quote':quote}
        record=deepcopy(case['case'])
        for field in ['past','future']:
            if field not in case:continue
            record[field]=[]
            for event_id,when,meta,refs,text,treatment in case[field]:
                record[field].append({**deepcopy(packet['event_metadata'][meta]),'event_id':identifier(event_id),
                    'occurred_at':packet['times'][when],'source_refs':[source(ref) for ref in refs],
                    'text':source(text['source'])['quote'] if 'source' in text else text['text'],
                    'treatment_ref':identifier(treatment) if treatment is not None else None})
        records.append(record)
    return records
