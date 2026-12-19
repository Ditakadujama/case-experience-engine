"""Parse timestamped original progress documents, never infer time from import dates."""
import hashlib
import re
from datetime import datetime, timezone, timedelta
from .models import Event, SourceRef, Timeline
from .treatment_status import classify_action

LOCAL_TZ=timezone(timedelta(hours=8))
HEADER=re.compile(r'病程记录-(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2})([^:\n。]{0,50})[:：]')
ANY_HEADER=re.compile(r'[\u4e00-\u9fffA-Za-z]{2,24}-\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}')
ALLOWED=('病程','查房','抢救','治疗')
EXCLUDED=('出院','转出','同意','告知','讨论','签名','授权')


def parse_rows(patient_id, rows):
    events=[];seen=set();excluded=0
    for row in rows:
        text=str(row.get('operation_record') or '')
        matches=list(HEADER.finditer(text))
        version=hashlib.sha256(text.encode()).hexdigest()
        for i,match in enumerate(matches):
            title=match[2]
            if not any(x in title for x in ALLOWED) or any(x in title for x in EXCLUDED):
                excluded+=1;continue
            stamp=datetime.strptime(match[1],'%Y/%m/%d %H:%M:%S').replace(tzinfo=LOCAL_TZ)
            end=matches[i+1].start() if i+1<len(matches) else len(text)
            next_header=ANY_HEADER.search(text,match.end())
            if next_header:end=min(end,next_header.start())
            segment=text[match.end():end]
            trimmed=segment.strip()
            body=trimmed.strip('。')
            body_start=(match.end()+len(segment)-len(segment.lstrip())
                        +len(trimmed)-len(trimmed.lstrip('。')))
            if body in ('','null','None') or len(body)<15 or re.fullmatch(r'[0-9\s:/.+\-]+',body):continue
            # Each original document timestamp supports knowledge by documentation,
            # not an invented precise time of treatment or physiological change.
            for offset in range(0,len(body),3500):
                quote=body[offset:offset+3500]
                fingerprint=hashlib.sha256((stamp.isoformat()+quote).encode()).hexdigest()
                if fingerprint in seen:continue
                seen.add(fingerprint)
                eid=f'RAW_{row["id"]}_{match.start()}_{offset}'
                ref=SourceRef(source_id=eid+'_source',version=version,record_id=str(row['id']),field='operation_record',quote=quote,
                              source_start=body_start+offset,source_end=body_start+offset+len(quote),
                              source_system='medical_records',verification_status='original_record')
                events.append(Event(event_id=eid,occurred_at=stamp,available_at=stamp,kind='observation',text=quote,
                    clinical_phase=title,time_basis='document_timestamp',recorded_at=stamp,
                    availability_basis='document_timestamp',source_refs=[ref]))
                # Treatment references point to verbatim documented action sentences.
                sentence_start=body_start+offset
                for j,sentence in enumerate(re.split(r'[。；，,\n]',quote)):
                    status=classify_action(sentence)
                    if status is not None:
                        action_id=eid+f'_tx_{j}'
                        txref=SourceRef(source_id=action_id+'_source',version=version,record_id=str(row['id']),field='operation_record',quote=sentence,
                                       source_start=sentence_start,source_end=sentence_start+len(sentence),
                                       source_system='medical_records',verification_status='original_record')
                        performed=status in {'EXECUTED','CONTINUED','STOPPED'}
                        events.append(Event(event_id=action_id,occurred_at=stamp,available_at=stamp,kind='treatment' if performed else 'observation',
                            text=sentence,treatment_ref=action_id if performed else None,action_status=status,
                            clinical_phase=title,time_basis='document_timestamp',recorded_at=stamp,
                            availability_basis='document_timestamp',source_refs=[txref]))
                    sentence_start+=len(sentence)+1
    if not events:raise ValueError('NO_TIMESTAMPED_ORIGINAL_PROGRESS_DOCUMENT')
    events.sort(key=lambda e:(e.available_at,e.event_id))
    return Timeline(case_id=patient_id,patient_id=patient_id,dataset='clinical',provenance_kind='original_timestamped',
        complete_through=max(e.available_at for e in events),events=events),{
        'time_basis':'original_document_header','excluded_document_count':excluded,
        'limitations':['以原始病程文书记录时间作为信息可知时点，不能视为精确生理事件或治疗实施时间；源系统需保证文书时间真实性。',
                       '无可靠记录时间的医嘱、监测、患者概况及累计摘要未进入历史时点索引。']}
