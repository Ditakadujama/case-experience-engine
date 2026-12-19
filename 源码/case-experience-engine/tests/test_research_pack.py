from copy import deepcopy
import json

import pytest

from case_experience.demo import demo_timelines
from case_experience.research_pack import pack_records,unpack_records


def overlapping():
    first=next(demo_timelines(1)).events[0].model_dump(mode='json')
    text='左下肢无力，给予支持。'
    first.update(event_id='SUM_1_0',text=text)
    first['source_refs'][0].update(source_id='SUM_1_0',quote=text,source_start=0,source_end=len(text))
    treatment=deepcopy(first);quote='给予支持'
    treatment.update(event_id='SUM_1_TX0',text=quote,kind='treatment',action_status='EXECUTED',treatment_ref='SUM_1_TX0')
    treatment['source_refs'][0].update(source_id='SUM_1_TX0',quote=quote,
        source_start=text.index(quote),source_end=text.index(quote)+len(quote))
    return [{'case_id':'SYN_CASE','anchor_time':first['occurred_at'],'past':[first,treatment],'future':[]}]


def test_overlapping_quotes_and_all_event_fields_roundtrip_without_body_duplication():
    records=overlapping();original=deepcopy(records)
    packet=pack_records(records)
    assert unpack_records(packet)==records==original
    assert unpack_records(json.loads(json.dumps(packet,ensure_ascii=False)))==original
    assert len(packet['cases'][0]['source_groups'])==1
    assert len(packet['cases'][0]['source_groups'][0]['blocks'])==1
    assert json.dumps(packet,ensure_ascii=False).count('给予支持')==1


def test_past_only_pack_does_not_introduce_future_source_text():
    record=overlapping()[0]
    future=deepcopy(record['past'][0]);future['text']='SYNTHETIC_FUTURE_ONLY'
    future['source_refs'][0].update(quote=future['text'],source_id='FUTURE_SOURCE',source_start=None,source_end=None)
    future['event_id']='FUTURE_EVENT';record['future']=[future]
    past_only={key:value for key,value in record.items() if key!='future'}
    packet=pack_records([past_only])
    assert unpack_records(packet)==[past_only]
    assert 'future' not in packet['cases'][0]
    assert 'SYNTHETIC_FUTURE_ONLY' not in json.dumps(packet)


@pytest.mark.parametrize('failure',['overlap','same_id'])
def test_inconsistent_source_intervals_or_duplicate_ids_are_rejected_without_mutation(failure):
    records=overlapping();ref=records[0]['past'][1]['source_refs'][0]
    ref.update(quote='CONFLICT',source_start=0,source_end=len('CONFLICT'))
    if failure=='same_id':ref['source_id']=records[0]['past'][0]['source_refs'][0]['source_id']
    original=deepcopy(records)
    with pytest.raises(ValueError):pack_records(records)
    assert records==original


def test_unknown_offsets_multiple_sources_and_literal_event_text_are_preserved():
    records=overlapping();event=records[0]['past'][0]
    event['text']='保留与来源引文不同的完整事件文本'
    event['source_refs'][0].update(source_start=None,source_end=None)
    other=deepcopy(event['source_refs'][0]);other.update(source_id='OTHER_SOURCE',field='another_field')
    event['source_refs'].append(other)
    assert unpack_records(pack_records(records))==records
