from contextlib import contextmanager
from datetime import datetime, timezone
from dataclasses import replace
import hashlib
import json
import uuid

import pymysql

from .models import ArchiveRow, ExtractedRecord


def now(): return datetime.now(timezone.utc).isoformat()
def dump(value): return json.dumps(value, ensure_ascii=False, default=str, allow_nan=False)


class _Cursor:
    def __init__(self, cursor): self.cursor = cursor
    def fetchone(self):
        row=self.cursor.fetchone();return _Row(row) if row else None
    def fetchall(self): return [_Row(row) for row in self.cursor.fetchall()]


class _Row(dict):
    def __getitem__(self,key):
        return list(self.values())[key] if isinstance(key,int) else super().__getitem__(key)


class _Connection:
    def __init__(self, raw): self.raw = raw
    def execute(self, sql, args=()):
        # Internal callers written for the old DB-API used question-mark binds.
        if args and '?' in sql: sql=sql.replace('?', '%s')
        cursor = self.raw.cursor(); cursor.execute(sql, args)
        return _Cursor(cursor)


class Store:
    """Persistent application state in local MySQL. Vectors belong to Qdrant."""
    def __init__(self, settings):
        # Compatibility for the existing test suite: a temporary Path still means a
        # temporary *MySQL database*, never a SQLite file.
        if not hasattr(settings, 'state_db_name'):
            from .config import Settings
            base=Settings.load(); name='clinical_matcher_test_'+hashlib.sha256(str(settings).encode()).hexdigest()[:20]
            self.settings=replace(base,state_db_name=name)
            self._create_database()
        elif not settings.state_db_user:
            from .config import Settings
            base=Settings.load(); name='clinical_matcher_test_'+hashlib.sha256(str(settings.database).encode()).hexdigest()[:20]
            self.settings=replace(settings,state_db_host=base.state_db_host,state_db_port=base.state_db_port,
                                  state_db_user=base.state_db_user,state_db_password=base.state_db_password,state_db_name=name)
            self._create_database()
        else:
            self.settings=settings
        if not self.settings.state_db_name or not self.settings.state_db_user:
            raise ValueError('本地 MySQL 状态库未配置')
        self._initialize()

    def _create_database(self):
        connection=pymysql.connect(host=self.settings.state_db_host,port=self.settings.state_db_port,user=self.settings.state_db_user,
            password=self.settings.state_db_password,charset='utf8mb4',autocommit=True)
        try:
            with connection.cursor() as cursor:cursor.execute(f'CREATE DATABASE IF NOT EXISTS `{self.settings.state_db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci')
        finally:connection.close()

    def _open(self):
        return pymysql.connect(host=self.settings.state_db_host, port=self.settings.state_db_port,
            user=self.settings.state_db_user, password=self.settings.state_db_password,
            database=self.settings.state_db_name, charset='utf8mb4', connect_timeout=8,
            read_timeout=45, write_timeout=45, cursorclass=pymysql.cursors.DictCursor, autocommit=False)

    def _initialize(self):
        with self.connection() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS records (
              record_key VARCHAR(64) PRIMARY KEY, case_key VARCHAR(64) NOT NULL, patient_key VARCHAR(64) NOT NULL,
              archive_date DATE NOT NULL, content_hash CHAR(64) NOT NULL, payload LONGTEXT NOT NULL,
              KEY records_case_date (case_key,archive_date), KEY records_patient (patient_key)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci''')
            c.execute('''CREATE TABLE IF NOT EXISTS patient_labels (
              patient_key VARCHAR(64) PRIMARY KEY, patient_id TEXT NOT NULL, updated_at VARCHAR(40) NOT NULL
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci''')
            c.execute('ALTER TABLE patient_labels MODIFY patient_id TEXT NOT NULL')
            c.execute("""CREATE TABLE IF NOT EXISTS summary_heads (
              parent_key VARCHAR(64) PRIMARY KEY, record_key VARCHAR(64) NOT NULL, content_hash VARCHAR(64) NOT NULL,
              through_date DATE NOT NULL, version_time VARCHAR(40) NOT NULL
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci""")
            c.execute("""CREATE TABLE IF NOT EXISTS summary_members (
              record_key VARCHAR(64) PRIMARY KEY, parent_key VARCHAR(64) NOT NULL, KEY summary_parent(parent_key)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci""")
            c.execute('''CREATE TABLE IF NOT EXISTS record_versions (
              record_key VARCHAR(64) NOT NULL, content_hash CHAR(64) NOT NULL, payload LONGTEXT NOT NULL,
              captured_at VARCHAR(40) NOT NULL, PRIMARY KEY(record_key,content_hash)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci''')
            c.execute('''CREATE TABLE IF NOT EXISTS extracts (
              record_key VARCHAR(64) NOT NULL, content_hash CHAR(64) NOT NULL, configuration CHAR(64) NOT NULL,
              payload LONGTEXT NOT NULL, updated_at VARCHAR(40) NOT NULL,
              PRIMARY KEY(record_key,content_hash,configuration)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci''')
            c.execute('''CREATE TABLE IF NOT EXISTS jobs (
              id CHAR(32) PRIMARY KEY, kind VARCHAR(32) NOT NULL, status VARCHAR(32) NOT NULL, progress DOUBLE NOT NULL,
              message TEXT NOT NULL, payload LONGTEXT NOT NULL, created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci''')
            c.execute('''CREATE TABLE IF NOT EXISTS results (
              id CHAR(32) PRIMARY KEY, payload LONGTEXT NOT NULL, created_at VARCHAR(40) NOT NULL, KEY results_created(created_at)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci''')
            c.execute('''CREATE TABLE IF NOT EXISTS feedback (
              result_id CHAR(32) NOT NULL, candidate_id VARCHAR(64) NOT NULL, verdict VARCHAR(32) NOT NULL,
              reason TEXT NOT NULL, updated_at VARCHAR(40) NOT NULL, PRIMARY KEY(result_id,candidate_id)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci''')
            c.execute('''CREATE TABLE IF NOT EXISTS api_usage (
              id BIGINT AUTO_INCREMENT PRIMARY KEY, role VARCHAR(32) NOT NULL, requested_model VARCHAR(255) NOT NULL,
              response_model VARCHAR(255) NOT NULL, duration_ms BIGINT NOT NULL, usage_json LONGTEXT NOT NULL,
              status VARCHAR(32) NOT NULL, created_at VARCHAR(40) NOT NULL, KEY usage_role(role)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci''')
            c.execute('''CREATE TABLE IF NOT EXISTS model_cache (
              cache_key CHAR(64) PRIMARY KEY, payload LONGTEXT NOT NULL, model VARCHAR(255) NOT NULL
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci''')

    @contextmanager
    def connection(self):
        raw = self._open()
        try:
            yield _Connection(raw); raw.commit()
        except Exception:
            raw.rollback(); raise
        finally: raw.close()

    def import_rows(self, rows: list[ArchiveRow]):
        from .summary import project_summary, source_group, version_time
        # Validate and project the entire batch before touching live records.
        summaries = [r for r in rows if r.input_kind == 'summary']
        projections = {(r.record_key,r.content_hash):project_summary(r) for r in summaries}
        ordinary = [r for r in rows if r.input_kind != 'summary']
        seen = {}
        for row in rows:
            if row.record_key in seen and seen[row.record_key] != row.content_hash:
                raise ValueError('同一来源记录 ID 存在不同内容，导入已取消')
            seen[row.record_key] = row.content_hash
        totals = {'added':0,'changed':0,'unchanged':0,'rows':0,'source_rows':len(rows),'summary_snapshots':len(summaries),'stale_snapshots':0}
        with self.connection() as c:
            # Version heads serialize concurrent imports of the same patient. Raw
            # source snapshots and old projections remain immutable for evidence.
            active = {}
            for row in sorted(summaries,key=lambda r:(source_group(r),r.archive_date,version_time(r),r.id)):
                c.execute('INSERT IGNORE INTO record_versions(record_key,content_hash,payload,captured_at) VALUES(%s,%s,%s,%s)',
                          (row.record_key,row.content_hash,row.model_dump_json(),now()))
                group = source_group(row)
                c.execute("INSERT IGNORE INTO summary_heads(parent_key,record_key,content_hash,through_date,version_time) VALUES(%s,'','','1900-01-01','')",(group,))
                head = c.execute('SELECT * FROM summary_heads WHERE parent_key=%s FOR UPDATE',(group,)).fetchone()
                rank = (str(row.archive_date),version_time(row))
                old_rank = (str(head['through_date']),head['version_time'])
                if rank < old_rank:
                    totals['stale_snapshots'] += 1
                    continue
                active[group] = row
                c.execute('UPDATE summary_heads SET record_key=%s,content_hash=%s,through_date=%s,version_time=%s WHERE parent_key=%s',
                          (row.record_key,row.content_hash,row.archive_date,version_time(row),group))
            projected=[]
            for group,row in active.items():
                current=projections[(row.record_key,row.content_hash)]
                keys={r.record_key for r in current}
                members=c.execute('SELECT record_key FROM summary_members WHERE parent_key=%s',(group,)).fetchall()
                for member in members:
                    if member['record_key'] not in keys:
                        c.execute('DELETE FROM records WHERE record_key=%s',(member['record_key'],))
                        c.execute('DELETE FROM summary_members WHERE record_key=%s',(member['record_key'],))
                for derived in current:
                    c.execute('INSERT INTO summary_members(record_key,parent_key) VALUES(%s,%s) ON DUPLICATE KEY UPDATE parent_key=VALUES(parent_key)',(derived.record_key,group))
                projected.extend(current)
            counts=self._import_rows(c,ordinary+projected)
            totals.update(counts)
        return totals

    def _import_rows(self, c, rows: list[ArchiveRow]):
        added=changed=unchanged=0
        for row in rows:
            c.execute('''INSERT INTO patient_labels(patient_key,patient_id,updated_at) VALUES(%s,%s,%s)
              ON DUPLICATE KEY UPDATE patient_id=VALUES(patient_id),updated_at=VALUES(updated_at)''',(row.patient_key,row.patient_id,now()))
            old=c.execute('SELECT content_hash FROM records WHERE record_key=%s',(row.record_key,)).fetchone()
            if old and old['content_hash']==row.content_hash: unchanged+=1; continue
            added+=old is None; changed+=old is not None; payload=row.model_dump_json()
            c.execute('''INSERT INTO records(record_key,case_key,patient_key,archive_date,content_hash,payload) VALUES(%s,%s,%s,%s,%s,%s)
              ON DUPLICATE KEY UPDATE case_key=VALUES(case_key),patient_key=VALUES(patient_key),archive_date=VALUES(archive_date),content_hash=VALUES(content_hash),payload=VALUES(payload)''',
              (row.record_key,row.case_key,row.patient_key,row.archive_date,row.content_hash,payload))
            c.execute('INSERT IGNORE INTO record_versions(record_key,content_hash,payload,captured_at) VALUES(%s,%s,%s,%s)',(row.record_key,row.content_hash,payload,now()))
        return {'added':added,'changed':changed,'unchanged':unchanged,'rows':len(rows)}

    def rows(self, case_key=None, cutoff=None, sources=None):
        sql='SELECT payload FROM records WHERE 1=1'; args=[]
        if case_key: sql+=' AND case_key=%s'; args.append(case_key)
        if cutoff: sql+=' AND archive_date<=%s'; args.append(str(cutoff))
        if sources:
            sql+=" AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.source')) IN ("+','.join(['%s']*len(sources))+')'
            args.extend(sources)
        sql+=' ORDER BY case_key,archive_date,record_key'
        with self.connection() as c: return [ArchiveRow.model_validate_json(row['payload']) for row in c.execute(sql,args).fetchall()]

    def cases(self, configuration, sources=None, minimum_start_date=None):
        conditions=[]
        args=[configuration]
        if sources:
            conditions.append("JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) IN ("+','.join(['%s']*len(sources))+')')
            args.extend(sources)
        where=(' WHERE '+' AND '.join(conditions)) if conditions else ''
        having=''
        if minimum_start_date:
            having=' HAVING MIN(r.archive_date) >= %s'
            args.append(str(minimum_start_date))
        with self.connection() as c:
            rows=c.execute('''SELECT r.case_key,r.patient_key,MAX(p.patient_id) patient_id,MIN(r.archive_date) first_date,MAX(r.archive_date) last_date,COUNT(*) records,
              MAX(JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source'))) dataset,MAX(JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.metadata.demo_label'))) demo_label,
              MAX(JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.input_kind'))) input_kind,
              SUM(CASE WHEN e.payload IS NOT NULL AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.status'))='ready' THEN 1 ELSE 0 END) ready,
              SUM(CASE WHEN e.payload IS NOT NULL AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.status'))='partial' THEN 1 ELSE 0 END) partial,
              SUM(CASE WHEN e.payload IS NOT NULL AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.status'))='failed' THEN 1 ELSE 0 END) failed
              FROM records r LEFT JOIN patient_labels p ON p.patient_key=r.patient_key
              LEFT JOIN extracts e ON e.record_key=r.record_key AND e.content_hash=r.content_hash AND e.configuration=%s'''+where+'''
              GROUP BY r.case_key,r.patient_key'''+having+''' ORDER BY first_date DESC,r.case_key''',args).fetchall()
        return [{**row,'first_date':str(row['first_date']),'last_date':str(row['last_date']),
          'label':('演示 · '+(row['demo_label'] or row['case_key'][:8].upper())) if row['dataset']=='synthetic' else '患者 '+(row['patient_id'] or row['patient_key'])+' · '+str(row['first_date'])+' 至 '+str(row['last_date'])} for row in rows]

    def patient_labels(self, patient_keys):
        keys=sorted(set(patient_keys))
        if not keys:return {}
        with self.connection() as c:
            rows=c.execute('SELECT patient_key,patient_id FROM patient_labels WHERE patient_key IN ('+','.join(['%s']*len(keys))+')',keys).fetchall()
        return {row['patient_key']:row['patient_id'] for row in rows}

    def recall_status(self, configuration, sources=None):
        """Count active fact availability without loading sources or repairing caches."""
        from .config import VALIDATION_VERSION
        condition=" WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.input_kind'))='summary_day'"
        args=[VALIDATION_VERSION,VALIDATION_VERSION,configuration]
        if sources:
            condition+=" AND JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) IN ("+','.join(['%s']*len(sources))+')'
            args.extend(sources)
        with self.connection() as connection:
            row=connection.execute('''SELECT COUNT(*) source_cases,COALESCE(SUM(has_facts),0) cases_with_facts,
                COALESCE(SUM(unvalidated),0) cases_with_unvalidated_facts FROM (
                SELECT r.case_key,MAX(CASE WHEN JSON_LENGTH(e.payload,'$.facts')>0
                    AND JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.validation_version'))=%s THEN 1 ELSE 0 END) has_facts,
                MAX(CASE WHEN JSON_LENGTH(e.payload,'$.facts')>0
                    AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(e.payload,'$.validation_version')),'')<>%s THEN 1 ELSE 0 END) unvalidated
                FROM records r LEFT JOIN extracts e ON e.record_key=r.record_key AND e.content_hash=r.content_hash
                    AND e.configuration=%s'''+condition+' GROUP BY r.case_key) availability',args).fetchone()
        return {name:int(row[name]) for name in ('source_cases','cases_with_facts','cases_with_unvalidated_facts')}

    def recall_cases(self, configuration, sources=None):
        """Stream the fact index without loading full source bodies into memory.

        Source snapshots remain in record_versions and are loaded only when a
        selected candidate's provenance is checked. No matching gate is changed.
        """
        from .config import VALIDATION_VERSION
        from .trajectory import CLINICAL_KINDS

        def decoded(value, default):
            return json.loads(value) if isinstance(value, (str, bytes)) else default if value is None else value

        sql='''SELECT r.case_key,r.patient_key,r.record_key,r.content_hash,r.archive_date,
            COALESCE(p.patient_id,r.patient_key) patient_id,
            JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) source,
            JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.input_kind')) input_kind,
            JSON_EXTRACT(r.payload,'$.metadata.projection_warnings') projection_warnings,
            JSON_EXTRACT(r.payload,'$.metadata.episode_ambiguous') episode_ambiguous,
            JSON_EXTRACT(r.payload,'$.metadata.temporal_ambiguous') temporal_ambiguous,
            JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.metadata.summary_through_date')) summary_through_date,
            JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.metadata.source_record_key')) source_record_key,
            JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.metadata.source_content_hash')) source_content_hash,
            e.payload extraction
            FROM records r LEFT JOIN patient_labels p ON p.patient_key=r.patient_key
            LEFT JOIN extracts e ON e.record_key=r.record_key AND e.content_hash=r.content_hash
                AND e.configuration=%s'''
        args=[configuration]
        if sources:
            sql+=" WHERE JSON_UNQUOTE(JSON_EXTRACT(r.payload,'$.source')) IN ("+','.join(['%s']*len(sources))+')'
            args.extend(sources)
        sql+=' ORDER BY r.case_key,r.archive_date,r.record_key'
        cases={};dates={}
        connection=self._open()
        try:
            with connection.cursor(pymysql.cursors.SSDictCursor) as cursor:
                cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
                cursor.execute(sql,args)
                for row in cursor:
                    key=row['case_key']
                    case=cases.setdefault(key,{'records':[],'facts':[],'warnings':[],
                        'missing_records':0,'incomplete_records':0,'gaps':[],
                        'dataset':row['source'],'input_kind':row['input_kind'],
                        'patient_key':row['patient_key'],'patient_id':row['patient_id'],
                        'episode_ambiguous':False})
                    dates.setdefault(key,set()).add(row['archive_date'])
                    case['episode_ambiguous'] |= bool(decoded(row['episode_ambiguous'],False) or decoded(row['temporal_ambiguous'],False))
                    case['warnings'].extend(decoded(row['projection_warnings'],[]))
                    extraction=ExtractedRecord.model_validate_json(row['extraction']) if row['extraction'] else None
                    if extraction and extraction.validation_version!=VALIDATION_VERSION:
                        # Preserve existing revalidation of legacy facts. Fetch
                        # just this immutable row, rather than all source bodies.
                        with self.connection() as saved:
                            original=saved.execute('SELECT payload FROM record_versions WHERE record_key=%s AND content_hash=%s',
                                (row['record_key'],row['content_hash'])).fetchone()
                        if original is None:raise ValueError('旧事实对应的来源版本缺失，不能用于召回')
                        extraction=self.get_extract(ArchiveRow.model_validate_json(original['payload']),configuration)
                    case['records'].append({'record_key':row['record_key'],'content_hash':row['content_hash'],
                        'date':str(row['archive_date']),'status':extraction.status if extraction else 'pending',
                        'warnings':list(extraction.warnings) if extraction else [],'input_kind':row['input_kind'],
                        'summary_through_date':None if row['summary_through_date']=='null' else row['summary_through_date'],
                        'source_record_key':None if row['source_record_key']=='null' else row['source_record_key'],
                        'source_content_hash':None if row['source_content_hash']=='null' else row['source_content_hash']})
                    if extraction is None:
                        case['missing_records']+=1
                        continue
                    case['facts'].extend(extraction.facts)
                    case['warnings'].extend(extraction.warnings)
                    if extraction.status!='ready' or not any(f.role=='current' and (f.kind in CLINICAL_KINDS or f.critical) for f in extraction.facts):
                        case['incomplete_records']+=1
                        if not extraction.facts:case['warnings'].append('部分归档日没有可用临床事实，不能视为病情正常或阶段已匹配')
            connection.rollback()
        finally:
            connection.close()
        for key,case in cases.items():
            case['warnings']=list(dict.fromkeys(case['warnings']))
            days=sorted(dates[key])
            case['gaps']=[{'after':str(a),'before':str(b),'days':(b-a).days-1}
                for a,b in zip(days,days[1:]) if (b-a).days>1]
        return cases

    def get_extracts(self, rows, config):
        from .config import VALIDATION_VERSION
        wanted={row.record_key:row for row in rows}
        saved=[]
        pairs=[(row.record_key,row.content_hash) for row in rows]
        with self.connection() as c:
            for start in range(0,len(pairs),500):
                batch=pairs[start:start+500]
                placeholders=','.join(['(%s,%s)']*len(batch))
                args=[config]+[value for pair in batch for value in pair]
                saved.extend(c.execute(f'SELECT record_key,payload FROM extracts WHERE configuration=%s AND (record_key,content_hash) IN ({placeholders})',args).fetchall())
        result={}
        for value in saved:
            key=value['record_key']
            if key not in wanted:continue
            extraction=ExtractedRecord.model_validate_json(value['payload'])
            if extraction.validation_version!=VALIDATION_VERSION:extraction=self.get_extract(wanted[key],config)
            result[key]=extraction
        return result

    def get_extract(self,row,config):
        with self.connection() as c: value=c.execute('SELECT payload FROM extracts WHERE record_key=%s AND content_hash=%s AND configuration=%s',(row.record_key,row.content_hash,config)).fetchone()
        if not value:return None
        result=ExtractedRecord.model_validate_json(value['payload'])
        from .config import VALIDATION_VERSION
        if result.validation_version!=VALIDATION_VERSION:
            from .extract import validate_fact
            from .extract import segments
            group=[part for parts in segments(row,7000) for part in parts];facts=[];invalid=0
            for fact in result.facts:
                item=fact.model_dump(mode='json');item.update({'field':fact.evidence.field,'quote':fact.evidence.quote})
                try:facts.append(validate_fact(item,row,group))
                except (ValueError,TypeError,AttributeError):invalid+=1
            result.facts=facts;result.validation_version=VALIDATION_VERSION
            if invalid:
                result.status='partial' if facts else 'failed';result.warnings.append(f'现行证据规则复核未通过 {invalid} 条旧抽取，请重新构建')
            self.save_extract(row,result)
        return result

    def save_extract(self,row,extraction):
        with self.connection() as c: c.execute('''INSERT INTO extracts(record_key,content_hash,configuration,payload,updated_at) VALUES(%s,%s,%s,%s,%s)
          ON DUPLICATE KEY UPDATE payload=VALUES(payload),updated_at=VALUES(updated_at)''',(row.record_key,row.content_hash,extraction.configuration,extraction.model_dump_json(),now()))

    def job_create(self,kind):
        job_id=uuid.uuid4().hex
        with self.connection() as c:c.execute('INSERT INTO jobs VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',(job_id,kind,'queued',0,'等待处理','{}',now(),now()))
        return job_id
    def job_update(self,job_id,status,progress,message,payload=None):
        with self.connection() as c:c.execute('UPDATE jobs SET status=%s,progress=%s,message=%s,payload=%s,updated_at=%s WHERE id=%s',(status,progress,message,dump(payload or {}),now(),job_id))
    def job(self,job_id):
        with self.connection() as c: row=c.execute('SELECT * FROM jobs WHERE id=%s',(job_id,)).fetchone()
        return {**row,'payload':json.loads(row['payload'])} if row else None
    def jobs(self):
        with self.connection() as c:return c.execute('SELECT id,kind,status,progress,message,created_at FROM jobs ORDER BY created_at DESC LIMIT 20').fetchall()
    def interrupt_stale_jobs(self):
        with self.connection() as c:c.execute("UPDATE jobs SET status='interrupted',message='服务重启，任务未完成；可重新运行并复用已保存进度' WHERE status IN ('queued','running')")

    def save_result(self,result):
        result_id=uuid.uuid4().hex;result['id']=result_id;result['created_at']=now()
        with self.connection() as c:c.execute('INSERT INTO results VALUES(%s,%s,%s)',(result_id,dump(result),now()))
        return result
    def result(self,result_id):
        with self.connection() as c:row=c.execute('SELECT payload FROM results WHERE id=%s',(result_id,)).fetchone()
        return json.loads(row['payload']) if row else None
    def result_query(self,result):
        facts_by_version={}
        for fact in result['query_facts']:
            evidence=fact['evidence'];facts_by_version.setdefault((evidence['record_key'],evidence['content_hash']),[]).append(fact)
        refs=result.get('query_records');warnings=[];complete=refs is not None
        if refs is None:
            refs=[{'record_key':key,'content_hash':version,'date':facts[0]['archive_date'],'status':'historical','warnings':[]} for (key,version),facts in facts_by_version.items()]
            warnings.append('早期结果未保存完整输入清单，仅按已保存证据还原；没有事实的归档记录可能缺失，处理状态也无法还原。')
        if result.get('time_scope')=='retrospective':warnings.append(result['scope'])
        records=[]
        with self.connection() as c:
            for ref in sorted(refs,key=lambda row:(row['date'],row['record_key'])):
                key=(ref['record_key'],ref['content_hash']);row=c.execute('SELECT payload FROM record_versions WHERE record_key=%s AND content_hash=%s',key).fetchone();record_warnings=list(ref.get('warnings',[]))
                if not row: complete=False;record_warnings.append('本次匹配使用的原文版本不可用，未替换为当前原文。')
                records.append({**ref,'warnings':record_warnings,'facts':facts_by_version.get(key,[]),'fields':json.loads(row['payload'])['fields'] if row else {},'source_available':row is not None})
        return {'case_id':result['request']['case_id'],'label':result['query_label'],'result_id':result['id'],'cutoff':result['request']['cutoff'],'records':records,'warnings':warnings,'snapshot_complete':complete}
    def results(self,limit=100):
        sql='SELECT payload FROM results ORDER BY created_at DESC'+(' LIMIT %s' if limit is not None else '')
        with self.connection() as c:rows=c.execute(sql,() if limit is None else (limit,)).fetchall()
        return [json.loads(row['payload']) for row in rows]
    def cached_model(self,key):
        with self.connection() as c:row=c.execute('SELECT payload,model FROM model_cache WHERE cache_key=%s',(key,)).fetchone()
        return (json.loads(row['payload']),row['model']) if row else None
    def cache_model(self,key,payload,model):
        with self.connection() as c:c.execute('INSERT INTO model_cache VALUES(%s,%s,%s) ON DUPLICATE KEY UPDATE payload=VALUES(payload),model=VALUES(model)',(key,dump(payload),model))
    def feedback(self,item):
        result=self.result(item.result_id)
        if not result:raise ValueError('匹配结果不存在')
        if item.verdict=='none_acceptable':
            if item.candidate_id:raise ValueError('整次查询评价不应指定候选')
        elif item.candidate_id not in {candidate['case_id'] for candidate in result['candidates']}:raise ValueError('候选不属于本次结果')
        with self.connection() as c:
            if item.verdict=='none_acceptable' and c.execute("SELECT 1 FROM feedback WHERE result_id=%s AND verdict='acceptable'",(item.result_id,)).fetchone():raise ValueError('已有候选被评价为可接受，请先修改该候选的评价')
            if item.verdict=='acceptable':c.execute("DELETE FROM feedback WHERE result_id=%s AND candidate_id=''",(item.result_id,))
            c.execute('INSERT INTO feedback VALUES(%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE verdict=VALUES(verdict),reason=VALUES(reason),updated_at=VALUES(updated_at)',(item.result_id,item.candidate_id,item.verdict,item.reason,now()))
    def all_feedback(self):
        with self.connection() as c:return c.execute('SELECT * FROM feedback ORDER BY updated_at DESC').fetchall()
    def usage(self,role,requested,response,duration,usage,status):
        with self.connection() as c:c.execute('INSERT INTO api_usage(role,requested_model,response_model,duration_ms,usage_json,status,created_at) VALUES(%s,%s,%s,%s,%s,%s,%s)',(role,requested,response,duration,dump(usage),status,now()))
    def usage_summary(self):
        with self.connection() as c:return c.execute('''SELECT role,requested_model,response_model,COUNT(*) calls,SUM(duration_ms) total_ms,SUM(CASE WHEN status='ok' THEN 0 ELSE 1 END) failures,SUM(COALESCE(CAST(JSON_UNQUOTE(JSON_EXTRACT(usage_json,'$.total_tokens')) AS UNSIGNED),0)) tokens FROM api_usage GROUP BY role,requested_model,response_model''').fetchall()
