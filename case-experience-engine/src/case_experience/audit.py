import json
import sqlite3
import statistics
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from contextlib import asynccontextmanager
from collections import Counter
from .private_io import private_descriptor, write_private_text


def jsonable(value):
    if hasattr(value, 'model_dump'):
        return value.model_dump(mode='json')
    if isinstance(value, (datetime, Path)):
        return str(value)
    raise TypeError(type(value).__name__)


class Trace:
    def __init__(self, root, request_id, settings):
        self.trace_id = request_id + '_' + uuid4().hex[:12]
        Path(root).mkdir(parents=True,exist_ok=True,mode=0o700)
        self.path = Path(root)/self.trace_id
        self.path.mkdir(parents=True, mode=0o700)
        self.timings = {}; self.errors = {}; self.started = perf_counter()
        self.save('manifest', {'request_id':request_id,'trace_id':self.trace_id,
                              'timestamp':datetime.now(timezone.utc).isoformat(), 'configuration':settings.public()})

    def save(self, name, value):
        path = self.path/(name+'.json')
        data = json.dumps(value, ensure_ascii=False, indent=2, default=jsonable)
        write_private_text(path,data)

    @asynccontextmanager
    async def stage(self, name):
        begin=perf_counter()
        try:
            yield
        except BaseException as exc:
            self.errors[name] = type(exc).__name__
            raise
        finally:
            self.timings[name]=round((perf_counter()-begin)*1000,3)
            self.save('timings', {'timings_ms':self.timings,'errors':self.errors})

    def finish(self, response):
        self.timings['total']=round((perf_counter()-self.started)*1000,3)
        response.timings_ms=dict(self.timings)
        self.save('response',response)
        db=Path(self.path.parent)/'metrics.sqlite3'
        with private_descriptor(db):
            pass
        with sqlite3.connect(db,timeout=10) as c:
            c.execute('CREATE TABLE IF NOT EXISTS metrics (trace_id TEXT PRIMARY KEY,status TEXT,mode TEXT,timings TEXT,errors TEXT)')
            c.execute('INSERT OR REPLACE INTO metrics VALUES (?,?,?,?,?)',
                      (self.trace_id,response.status,response.mode,json.dumps(self.timings),json.dumps(self.errors)))


def metrics(root):
    path=Path(root)/'metrics.sqlite3'
    if not path.exists():
        return {'requests':0,'steps':{}}
    with sqlite3.connect(path) as c:
        rows=c.execute('SELECT status,mode,timings,errors FROM metrics ORDER BY rowid DESC LIMIT 10000').fetchall()
    groups={}
    for mode in ('live','demo'):
        items=[r for r in rows if r[1]==mode]; steps={}
        for _,_,timings,errors in items:
            errors=json.loads(errors)
            for name,value in json.loads(timings).items():
                entry=steps.setdefault(name,{'values':[],'failures':0,'timeout_count':0})
                entry['values'].append(value)
                err=errors.get(name)
                entry['failures']+=bool(err)
                entry['timeout_count']+=err in ('TimeoutError','CancelledError')
        for entry in steps.values():
            values=sorted(entry.pop('values'));n=len(values)
            entry.update({'samples':n,'p50_ms':statistics.median(values),'p95_ms':values[max(0,__import__('math').ceil(.95*n)-1)],'failure_rate':entry['failures']/n})
        statuses=Counter(r[0] for r in items)
        groups[mode]={'requests':len(items),'statuses':dict(sorted(statuses.items())),'steps':steps}
    return {'requests':len(rows),'window':'latest 10000','groups':groups}


def latest_successful(root, mode, source_name=None, patient_id=None):
    """Read saved answers without caching clinical data across requests."""
    files=[]
    for path in Path(root).glob('*/answer_response.json'):
        try:files.append((path.stat().st_mtime,path))
        except OSError:continue
    files.sort(key=lambda item:item[0],reverse=True)
    for _,file in files:
        try:
            result=json.loads(file.read_text())
            if not isinstance(result,dict):continue
            experience=result.get('experience')
            if result.get('mode')!=mode or result.get('status')!='READY' or not isinstance(experience,dict) or experience.get('status')!='READY':continue
            if result.get('case_experience_used') is False:continue
            if source_name and result.get('data_source')!=source_name:continue
            request=json.loads((file.parent/'00_question.json').read_text())
            if not isinstance(request,dict):continue
            if patient_id and request.get('query_patient_id')!=patient_id:continue
            return {'request':request,'result':result}
        except (OSError,ValueError):continue
    return None


def latest_saved_result(root, mode, source_name, patient_id, workspace='main'):
    """Replay a patient's last completed result; never run models on selection."""
    names=('cross_check_response.json',) if workspace=='cross-check' else ('answer_response.json','response.json')
    files=[]
    for name in names:
        for path in Path(root).glob('*/'+name):
            try:
                # An answer's response.json is only its intermediate experience.
                if name=='response.json' and (path.parent/'answer_response.json').exists():continue
                files.append((path.stat().st_mtime,path))
            except OSError:continue
    files.sort(key=lambda item:item[0],reverse=True)
    for stamp,path in files:
        try:
            request=json.loads((path.parent/'00_question.json').read_text())
            if not isinstance(request,dict) or request.get('query_patient_id')!=patient_id:continue
            # Independent cross-check routes are not ordinary workbench runs.
            if workspace=='main' and str(request.get('request_id','')).startswith('CROSS_'):continue
            result=json.loads(path.read_text())
            if not isinstance(result,dict) or result.get('mode')!=mode or result.get('status')!='READY':continue
            provenance=result.get('provenance') or {}
            if source_name and result.get('data_source',provenance.get('data_source'))!=source_name:continue
            if path.name=='answer_response.json':
                if not result.get('answer'):continue
                action='answer' if request.get('use_case',True) else 'baseline'
            elif path.name=='cross_check_response.json':
                if not result.get('comparison'):continue
                action='cross-check'
            else:
                if not result.get('case_useful') or not result.get('case_experience_bundle'):continue
                action='build'
            return {'request':request,'result':result,'action':action,
                    'saved_at':datetime.fromtimestamp(stamp,timezone.utc).isoformat()}
        except (OSError,ValueError,TypeError,AttributeError):continue
    return None
