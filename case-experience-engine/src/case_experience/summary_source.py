"""Read-only cumulative ICU summaries; event dates never mean historical availability."""
import asyncio
from contextlib import contextmanager, suppress
import hashlib
import json
import re
from datetime import datetime, time
from zoneinfo import ZoneInfo
import pymysql
from .models import Timeline, Event, SourceRef
from .temporal import BoundaryError, split
from .treatment_status import classify_action
from .summary_dates import dated_sections, explicitly_dated_exam_sections

ZONE=ZoneInfo('Asia/Shanghai')
HEAD=re.compile(r'(?m)^[ \t]*(\d{4}-\d{2}-\d{2})[ \t]*[：:]')
TREND=re.compile(r'(?m)^\s*(?:病情发展趋势|病情总体趋势|总体病情趋势)[：:]?')
LIMITATIONS=[
 '回顾性病例经验分析：来源为累计摘要，按摘要事件日期比较病程；摘要可能受后续信息影响，不能代表历史时点已知病情。',
 '来源引用定位至累计摘要，尚未逐条核验原始病历的支持关系；摘要引文和版本一致不代表原始临床事实已核实。',
 '事件日期仅精确到天，00:00 是日期排序标记；摘要入库/更新时间不是临床信息可用时间，不能构造精确治疗后 6/24/48/72 小时窗口。',
 '纳入转科后情况中可归属日期的段落及检查汇总中逐句明确日期的已记录检查；无日期的背景和检查、检查计划及全程趋势不作为历史时点证据，遗漏不代表正常。',
]
FIELDS='id,patient_id,post_transfer_condition,transfer_before_or_reason,transfer_exam_results,summary_through_date,generated_at,created_at,updated_at'


def aware(value):
    return value.replace(tzinfo=ZONE) if value.tzinfo is None else value.astimezone(ZONE)


def snapshot_proof(row):
    return {'proof_version':'summary-snapshot-2','record_id':str(row['id']),
        'patient_id':str(row['patient_id']),'summary_through_date':str(row['summary_through_date']),
        **{field+'_sha256':hashlib.sha256(str(row.get(field) or '').encode()).hexdigest()
           for field in ('post_transfer_condition','transfer_exam_results','transfer_before_or_reason')},
        'snapshot_times':{key:str(row[key]) if row.get(key) is not None else None
            for key in ('generated_at','created_at','updated_at')}}


def parse_summary(row):
    cutoff=row.get('summary_through_date')
    if not cutoff:raise BoundaryError('SUMMARY_CUTOFF_MISSING')
    if isinstance(cutoff,str):cutoff=datetime.fromisoformat(cutoff).date()
    if isinstance(cutoff,datetime):cutoff=cutoff.date()
    stamps=[aware(row[k]) for k in ('generated_at','created_at','updated_at') if row.get(k)]
    if not stamps:raise BoundaryError('SUMMARY_SNAPSHOT_TIME_MISSING')
    available=max(stamps)
    version=hashlib.sha256(json.dumps(row,default=str,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    record=str(row['id']);patient=str(row['patient_id'])
    text=row.get('post_transfer_condition') or ''
    trend=TREND.search(text)
    if trend:text=text[:trend.start()]
    heads=list(HEAD.finditer(text));events=[];sections=[];exclusions=[]
    for i,head in enumerate(heads):
        day=datetime.strptime(head[1],'%Y-%m-%d').date()
        if day>cutoff:continue
        end=heads[i+1].start() if i+1<len(heads) else len(text)
        spans,omitted=dated_sections(text,head.end(),end,day,cutoff)
        sections.extend({'field':'post_transfer_condition',**span} for span in spans)
        exclusions.extend({'field':'post_transfer_condition',**item} for item in omitted)
    exam=row.get('transfer_exam_results') or ''
    spans,omitted=explicitly_dated_exam_sections(exam,cutoff)
    sections.extend({'field':'transfer_exam_results',**span} for span in spans)
    exclusions.extend({'field':'transfer_exam_results',**item} for item in omitted)
    for i,span in enumerate(sections):
        stamp=datetime.combine(span['date'],time.min,ZONE)
        field=span['field']
        section=row[field][span['start']:span['end']]
        for j,start in enumerate(range(0,len(section),3500)):
            quote=section[start:start+3500]
            sid=f'SUM_{record}_{i}_{j}'
            ref=SourceRef(source_id=sid,version=version,record_id=record,field=field,quote=quote,
                          source_start=span['start']+start,source_end=span['start']+start+len(quote),
                          source_system='icu_disease_summary',verification_status='summary_only')
            event=Event(event_id=sid,occurred_at=stamp,available_at=available,kind='observation',text=quote,
                        time_basis='summary_event_date',snapshot_at=available,availability_basis='summary_snapshot',source_refs=[ref])
            events.append(event)
        # Preserve non-actions too, but never give them an executed-treatment ref.
        sentence_offset=0
        for j,sentence in enumerate(re.split(r'[。；，,\n]',section)):
            sentence_start=sentence_offset
            sentence_offset+=len(sentence)+1
            status=classify_action(sentence)
            if 0<len(sentence)<=3500 and status is not None:
                sid=f'SUM_{record}_{i}_TX{j}'
                ref=SourceRef(source_id=sid,version=version,record_id=record,field=field,quote=sentence,
                              source_start=span['start']+sentence_start,source_end=span['start']+sentence_start+len(sentence),
                              source_system='icu_disease_summary',verification_status='summary_only')
                performed=status in {'EXECUTED','CONTINUED','STOPPED'}
                events.append(Event(event_id=sid,occurred_at=stamp,available_at=available,kind='treatment' if performed else 'observation',text=sentence,
                    treatment_ref=sid if performed else None,action_status=status,time_basis='summary_event_date',
                    snapshot_at=available,availability_basis='summary_snapshot',source_refs=[ref]))
    if not events:raise BoundaryError('SUMMARY_NO_DATED_EVENTS')
    events.sort(key=lambda e:(e.occurred_at,e.event_id))
    through=datetime.combine(cutoff,time.max,ZONE)
    return Timeline(case_id=patient,patient_id=patient,dataset='clinical',provenance_kind='retrospective_summary',
        complete_through=max(available,through),event_complete_through=through,events=events,source_exclusions=exclusions,
        raw_source_snapshot=json.loads(json.dumps(row,default=str,ensure_ascii=False)))


class SummarySource:
    def __init__(self,settings):
        self.s=settings
        for name in (settings.source_db_name,settings.source_table):
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',name):raise ValueError('摘要库和表名必须是合法标识符')
        self.table=f'`{settings.source_db_name}`.`{settings.source_table}`'
        self.semaphore=asyncio.Semaphore(settings.concurrency)
        self._reads=set()

    @contextmanager
    def _read_cursor(self, consistent_snapshot=False):
        connection=pymysql.connect(host=self.s.source_db_host,port=self.s.source_db_port,user=self.s.source_db_user,
            password=self.s.source_db_password,database=self.s.source_db_name,charset='utf8mb4',
            connect_timeout=10,read_timeout=30,cursorclass=pymysql.cursors.DictCursor)
        try:
            with connection.cursor() as cursor:
                cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY'
                               if consistent_snapshot else 'START TRANSACTION READ ONLY')
                yield cursor
        finally:
            try:
                with suppress(pymysql.Error):
                    connection.rollback()
            finally:
                connection.close()

    def read(self,sql,args=()):
        with self._read_cursor() as cursor:
            cursor.execute(sql,args)
            return cursor.fetchall()

    def profile(self):
        row=self.read(f'SELECT COUNT(*) AS rows_total, COUNT(DISTINCT patient_id) AS patients_total, '
            f'SUM(summary_through_date IS NULL) AS missing_cutoff, '
            f'SUM(generated_at IS NULL AND created_at IS NULL AND updated_at IS NULL) AS missing_snapshot_time FROM {self.table}')[0]
        return {'source':self.s.source_db_name+'.'+self.s.source_table,'analysis_scope':'retrospective_summary',
            **{k:int(v or 0) for k,v in row.items()},'limitations':LIMITATIONS}

    def catalog(self,limit=None):
        rows=self.read(f'SELECT id,patient_id,summary_through_date FROM {self.table} '
            'WHERE summary_through_date IS NOT NULL ORDER BY summary_through_date,id')
        latest={str(r['patient_id']):r for r in rows}
        selected=sorted(latest.items())[:limit]
        return [{'patient_id':p,'case_key':p,'record_id':r['id']} for p,r in selected]

    def snapshot_rows(self,limit=None):
        rows=self.read(f'SELECT {FIELDS} FROM {self.table} WHERE summary_through_date IS NOT NULL ORDER BY summary_through_date,id')
        latest={str(r['patient_id']):r for r in rows}
        return [latest[p] for p in sorted(latest)[:limit]]

    async def get(self,case_id):
        timeline,_=await self.get_with_snapshot(case_id)
        return timeline

    async def get_with_snapshot(self,case_id):
        return await self._run_read(self._get_with_snapshot,case_id)

    async def get_original_fields(self, keys):
        return await self._run_read(self._get_original_fields, keys)

    def _get_original_fields(self, keys):
        if not keys:
            return {}
        conditions = ' OR '.join(['(patient_id=%s AND archive_date=%s)'] * len(keys))
        fields = ('chief_complaint', 'instrument_test', 'checkout', 'examine', 'doctor_advice',
                  'inspection_visit', 'history_illness', 'surgery_record', 'monitor', 'operation_record')
        parents = {}
        with self._read_cursor(consistent_snapshot=True) as cursor:
            cursor.execute(
                'SELECT id,content_sha256,patient_id,archive_date,source_info_ids'
                ' FROM icu_daily_archive WHERE ' + conditions + ' ORDER BY id',
                tuple(value for pair in sorted(keys) for value in pair),
            )
            for archive in cursor.fetchall():
                key = (str(archive['patient_id']), str(archive['archive_date']))
                for record_id in json.loads(archive['source_info_ids'] or '[]'):
                    parents.setdefault((key, str(record_id)), archive)
            ids = sorted({record_id for _, record_id in parents})
            if not ids:
                return {}
            cursor.execute(
                'SELECT patient_id,date,info_id,' + ','.join(fields)
                + ' FROM patient_info WHERE info_id IN (' + ','.join(['%s'] * len(ids)) + ') ORDER BY info_id',
                ids,
            )
            rows = cursor.fetchall()
        result = {}
        for row in rows:
            key = (str(row['patient_id']), str(row['date']))
            archive = parents.get((key, str(row['info_id'])))
            if archive is None:
                continue
            records = result.setdefault(key, {})
            for field in fields:
                if row[field]:
                    records[(row['info_id'], field)] = {
                        'record_id': row['info_id'], 'archive_id': archive['id'],
                        'archive_version': archive['content_sha256'], 'field': field,
                        'text': row[field], 'sha256': hashlib.sha256(row[field].encode()).hexdigest(),
                    }
        return {key: list(records.values()) for key, records in result.items()}

    async def _run_read(self, read, *args):
        await self.semaphore.acquire()
        try:
            # Cancelling an await cannot stop a running DB thread. Keep its slot
            # until completion, while allowing the request timeout to return.
            worker=asyncio.create_task(asyncio.to_thread(read,*args))
        except BaseException:
            self.semaphore.release()
            raise
        self._reads.add(worker)
        worker.add_done_callback(self._read_finished)
        return await asyncio.shield(worker)

    def _read_finished(self,worker):
        self._reads.discard(worker)
        self.semaphore.release()
        # A cancelled caller may no longer be awaiting the worker's exception.
        if not worker.cancelled():worker.exception()

    def _get_with_snapshot(self,case_id):
        rows=self.read(f'SELECT {FIELDS} FROM {self.table} WHERE patient_id=%s '
            'ORDER BY summary_through_date DESC,id DESC LIMIT 1',(case_id,))
        if not rows:raise BoundaryError('PATIENT_NOT_FOUND_IN_CURRENT_SOURCE')
        row=rows[0]
        proof=snapshot_proof(row)
        return parse_summary(row),proof

    async def context(self,patient_id,anchor_time=None):
        timeline=await self.get(patient_id)
        anchor=datetime.fromisoformat(anchor_time.replace('Z','+00:00')) if anchor_time else max(e.occurred_at for e in timeline.events)
        if anchor.tzinfo is None:raise BoundaryError('比较时点必须包含时区')
        if anchor>timeline.event_complete_through:raise BoundaryError('比较时点超出摘要事件截止日期')
        past,_=split(timeline,anchor,allow_retrospective=True)
        observations=[e for e in past if e.kind=='observation']
        latest_date=max(e.occurred_at for e in observations)
        latest=[e for e in observations if e.occurred_at==latest_date]
        prefix='【回顾性摘要；可能受后续信息影响；事件日期按天，非当时已知病情】\n'
        def render(events,priority=()):
            pieces={};remaining=5400;shown_chars=0
            priority_ids={event.event_id for event in priority}
            allocation=list(priority)+[event for event in events if event.event_id not in priority_ids]
            for event in allocation:
                header=f'[{event.event_id} {event.occurred_at.isoformat()} 摘要事件]\n'
                room=remaining-len(header)-1
                if room<2:break
                text=event.text[:room]
                pieces[event.event_id]=header+text
                shown_chars+=len(text)
                remaining-=len(header)+len(text)+1
            omitted_chars=sum(len(event.text) for event in events)-shown_chars
            warning=('【载入不完整：本栏有'+str(omitted_chars)+'个原文字符未展示；未展示不代表未记录，请核对完整摘要。】\n'
                     if omitted_chars else '')
            return prefix+warning+'\n'.join(pieces[event.event_id] for event in events if event.event_id in pieces)
        # An observation is a source fragment, not a day of clinical course.
        # Reserve the previous selection's budget before adding earlier dates.
        recent_dates=sorted({event.occurred_at.date() for event in observations})[-3:]
        recent=[event for event in observations if event.occurred_at.date() in recent_dates]
        recent_scope='【近期范围：最近'+str(len(recent_dates))+'个有记录日期（非连续72小时）：'+', '.join(day.isoformat() for day in recent_dates)+'】\n'
        treatments=[e for e in past if e.kind=='treatment' and e.action_status in {'EXECUTED','CONTINUED'}
                    and e.occurred_at==latest_date]
        selected_treatments=treatments[:20]
        treatment_warning=('【治疗资料载入不完整：'+str(max(0,len(treatments)-20))+'条未展示，'
                           +str(sum(len(e.text)>500 for e in selected_treatments))
                           +'条正文被截短；未展示不代表未实施，请核对完整摘要。】\n'
                           if len(treatments)>20 or any(len(e.text)>500 for e in selected_treatments) else '')
        reference=observations[0].source_refs[0]
        metadata={'source_id':'SUMMARY_'+reference.record_id,'version':reference.version,
                  'available_time':max(e.available_at for e in observations).isoformat(),
                  'time_basis':'summary_snapshot'}
        return {'query_patient_id':patient_id,'query_anchor_time':anchor.isoformat(),'doctor_question':'请分析目前病情、主要风险及后续需要关注的问题。',
            'analysis_scope':'retrospective_summary','current_patient_key_context':{
                'patient_summary':treatment_warning+render(latest), 'recent_course':recent_scope+render(recent,observations[-3:]),
                'current_key_issues':[], 'current_treatments':[e.text[:500]+('【本条治疗原文已截短】' if len(e.text)>500 else '') for e in selected_treatments],
                'organ_support':[], 'source_metadata':{key:dict(metadata) for key in
                    ('patient_summary','recent_course','current_structured_state')}},'fixed_knowledge':[]}
