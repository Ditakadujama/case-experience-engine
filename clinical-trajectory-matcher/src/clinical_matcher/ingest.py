import json
import re
from datetime import date, datetime
import pymysql
from .models import ArchiveRow, ALL_TEXT_FIELDS, digest
from .summary import SUMMARY_FIELDS, project_summary


def normalize_row(raw: dict, source: str = "archive", encounter_column: str = "") -> ArchiveRow:
    is_summary = 'summary_through_date' in raw
    date_column = 'summary_through_date' if is_summary else 'archive_date'
    text_fields = SUMMARY_FIELDS if is_summary else ALL_TEXT_FIELDS
    if is_summary and str(raw.get('generation_status', 'generated')).lower() not in ('generated', 'ready', 'success', 'imported'):
        raise ValueError('摘要生成状态不是成功，未导入匹配库')
    for required in ("id", "patient_id", date_column):
        if raw.get(required) is None or not str(raw[required]).strip():
            raise ValueError(f"输入缺少 {required}")
    value=raw[date_column]
    if isinstance(value,datetime): value=value.date()
    elif not isinstance(value,date):
        value=date.fromisoformat(str(value).strip().split(' ')[0].split('T')[0])
    fields={k:str(raw.get(k) or '') for k in text_fields}
    if not any(fields[k].strip() for k in fields): raise ValueError("输入没有临床文本")
    meta={k:str(v) if isinstance(v,(datetime,date)) else v for k,v in raw.items() if k not in text_fields and k not in {'patient_id','id',date_column}}
    if isinstance(meta.get('source_info_ids'),str) and meta['source_info_ids'].strip():
        try:
            parsed=json.loads(meta['source_info_ids'])
            if not isinstance(parsed,list): raise ValueError()
            meta['source_info_ids']=parsed
        except (ValueError,TypeError): meta['source_ids_invalid']=True
    return ArchiveRow(id=str(raw['id']).strip(),patient_id=str(raw['patient_id']).strip(),archive_date=value,
        encounter_id=str(raw.get(encounter_column) or '') if encounter_column else '',
        fields=fields,metadata=meta,source=("summary" if source=="archive" else source+":summary") if is_summary else source,
        input_kind="summary" if is_summary else "archive",
        content_hash=digest([str(raw['patient_id']),str(value),fields,meta]))


def quality_flags(row: ArchiveRow):
    if row.input_kind=='summary_day': return list(row.metadata.get('projection_warnings',[]))
    flags=[]
    for field in ('rounds_record','progress_record'):
        text=row.fields.get(field,'').strip()
        if not text or text.startswith(('未见','无记录')): flags.append(f"{field}：无可用文书")
        elif text.endswith(('，','、',',','：')): flags.append(f"{field}：文书可能为摘录或截断")
    if '未展开' in row.fields.get('abnormal_labs_summary',''): flags.append('检验仅含部分异常，未列出不代表正常')
    if '最低' in row.fields.get('monitoring_data',''): flags.append('监测含极值摘要，不能作为完整连续曲线')
    if re.search(r'(\d{2}:\d{2}).{0,30}→(\d{2}:\d{2})',row.fields.get('monitoring_data','')):
        for a,b in re.findall(r'(\d{2}:\d{2}).{0,30}?→(\d{2}:\d{2})',row.fields['monitoring_data']):
            if b<a: flags.append('存在跨日或时间顺序不明确的摘要');break
    return flags


def identifier(name):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',name): raise ValueError("数据库标识符只能含字母、数字和下划线")
    return '`'+name+'`'


class MySQLSource:
    def __init__(self,settings): self.s=settings
    @property
    def source_name(self):
        # Keep this source isolated from historical CSV imports in the local state.
        return f"mysql:{self.s.source_db_name}.{self.s.source_table}"
    def connect(self):
        # PyMySQL uses a direct TCP socket; proxy environment variables are deliberately
        # irrelevant to this source connection.
        return pymysql.connect(host=self.s.source_db_host,port=self.s.source_db_port,user=self.s.source_db_user,password=self.s.source_db_password,
            database=self.s.source_db_name,charset='utf8mb4',connect_timeout=8,read_timeout=45,
            cursorclass=pymysql.cursors.DictCursor,autocommit=False)
    def profile(self):
        table=identifier(self.s.source_table)
        c=self.connect()
        try:
            with c.cursor() as q:
                q.execute('START TRANSACTION READ ONLY')
                q.execute('SELECT column_name,data_type FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position',(self.s.source_db_name,self.s.source_table))
                columns=q.fetchall()
                if not columns: return {'available':False,'reason':'配置的数据库中未找到病例源表','table':self.s.source_table}
                names={x['COLUMN_NAME'] if 'COLUMN_NAME' in x else x['column_name'] for x in columns}
                date_column='summary_through_date' if 'summary_through_date' in names else 'archive_date'
                missing={'id','patient_id',date_column}-names
                if missing: return {'available':False,'reason':'缺少必需列：'+','.join(sorted(missing))}
                if self.s.encounter_column and self.s.encounter_column not in names: return {'available':False,'reason':'配置的就诊标识列不存在'}
                q.execute(f'SELECT COUNT(*) records,COUNT(DISTINCT patient_id) patients,MIN({identifier(date_column)}) first_date,MAX({identifier(date_column)}) last_date FROM {table}')
                result=q.fetchone()
                return {'available':True,'table':self.s.source_table,'columns':sorted(names),'input_kind':'summary' if date_column=='summary_through_date' else 'archive',**{k:str(v) if isinstance(v,(date,datetime)) else v for k,v in result.items()}}
        finally: c.rollback();c.close()
    def read(self,patient_limit=100,row_limit=100000,patient_offset=0,with_report=False):
        table=identifier(self.s.source_table)
        if self.s.encounter_column: identifier(self.s.encounter_column)
        c=self.connect()
        try:
            with c.cursor() as q:
                q.execute('START TRANSACTION READ ONLY')
                q.execute('SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s',(self.s.source_db_name,self.s.source_table))
                names={x.get('COLUMN_NAME',x.get('column_name')) for x in q.fetchall()}
                is_summary='summary_through_date' in names
                date_column='summary_through_date' if is_summary else 'archive_date'
                required={'id','patient_id',date_column}
                if is_summary: required.add('post_transfer_condition')
                missing=required-names
                if missing: raise ValueError('源表缺少必需列：'+','.join(sorted(missing)))
                conditions=[];args=[]
                if is_summary:
                    # Null date and trend-only rows cannot form an observable trajectory.
                    conditions.extend([f'{identifier(date_column)} IS NOT NULL', "post_transfer_condition REGEXP %s"])
                    args.append(r'^[[:space:]]*[0-9]{4}-[0-9]{2}-[0-9]{2}[：:]')
                where=(' WHERE '+' AND '.join(conditions)) if conditions else ''
                q.execute(f'SELECT patient_id FROM {table}{where} GROUP BY patient_id ORDER BY MAX({identifier(date_column)}) DESC,patient_id LIMIT %s OFFSET %s',[*args,patient_limit,patient_offset])
                patients=[r['patient_id'] for r in q.fetchall()]
                if not patients:
                    report={'source':self.source_name,'patients':0,'patient_offset':patient_offset,'skipped':{},'input_kind':'summary' if is_summary else 'archive'}
                    return ([],report) if with_report else []
                placeholders=','.join(['%s']*len(patients))
                source_where=f'patient_id IN ({placeholders})'+((' AND '+' AND '.join(conditions)) if conditions else '')
                q.execute(f'SELECT * FROM {table} WHERE {source_where} ORDER BY patient_id,{identifier(date_column)},id LIMIT %s',[*patients,*args,row_limit+1])
                rows=q.fetchall()
                if len(rows)>row_limit: raise ValueError('本批病例超过行数限制，请减少患者数量；未导入不完整病程')
                accepted=[];skipped={}
                for raw in rows:
                    try:
                        row=normalize_row(raw,self.source_name,self.s.encounter_column)
                        # Reject only this source row when its cumulative summary cannot
                        # be projected. A malformed source row must not block other patients.
                        if row.input_kind=='summary': project_summary(row)
                        accepted.append(row)
                    except (ValueError,TypeError) as exc:
                        reason=str(exc)
                        skipped[reason]=skipped.get(reason,0)+1
                report={'source':self.source_name,'patients':len(patients),'patient_offset':patient_offset,
                        'source_rows':len(rows),'accepted_snapshots':len(accepted),'skipped':skipped,
                        'input_kind':'summary' if is_summary else 'archive'}
                return (accepted,report) if with_report else accepted
        finally: c.rollback();c.close()
