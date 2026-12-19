"""Opt-in private HTTP model-call evidence; no public artifact endpoint."""
import base64
import asyncio
from contextvars import ContextVar
from datetime import datetime,timezone
import hashlib
import json
import os
import re
from pathlib import Path
import stat
from urllib.parse import urlsplit,urlunsplit
from uuid import uuid4

current_provider_job=ContextVar('current_provider_job',default=None)


class AuditStorageError(RuntimeError):
    pass


def write_private_bytes(path,data):
    path=Path(path);directory=path.parent;temporary=None
    try:
        directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        info=directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o700 or info.st_uid!=os.geteuid():
            raise AuditStorageError('PRIVATE_AUDIT_DIRECTORY_REQUIRED')
        temporary=directory/('.audit-'+uuid4().hex+'.tmp')
        fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'wb') as stream:
            os.fchmod(stream.fileno(),0o600);stream.write(data);stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
    except AuditStorageError:raise
    except OSError as exc:raise AuditStorageError('PRIVATE_AUDIT_WRITE_FAILED') from exc
    finally:
        if temporary is not None:
            try:temporary.unlink(missing_ok=True)
            except OSError:pass


class PrivateProviderAudit:
    def __init__(self,directory,metadata,request,secrets=()):
        self.directory=Path(directory)
        self.secrets=tuple(value.encode() for value in secrets if value)
        self.path=self.directory/('CALL_'+uuid4().hex+'.json')
        url=urlsplit(str(request.url))
        # Credentials, query strings and fragments are never audit metadata.
        host=url.hostname or ''
        if ':' in host:host='['+host+']'
        if url.port:host+=':'+str(url.port)
        endpoint=urlunsplit((url.scheme,host,url.path,'',''))
        cleaned={key:self.redact(value.encode())[0].decode() if isinstance(value,str) else value
                 for key,value in {**metadata,'endpoint':endpoint}.items()}
        self.record={'format':'private-provider-http-1','call_id':self.path.stem,
            'started_at':datetime.now(timezone.utc).isoformat(),'state':'STARTED',
            'metadata':cleaned,'request':self.body(request.content),
            'model_weight_revision_verified':False,'semantic_validation':'NOT_ASSERTED'}
        self.save()

    def redact(self,body):
        count=0
        for value in self.secrets:
            count+=body.count(value);body=body.replace(value,b'[redacted]')
        return body,count

    def body(self,raw):
        stored,count=self.redact(raw)
        return {'body_base64':base64.b64encode(stored).decode(),
                'original_sha256':hashlib.sha256(raw).hexdigest(),
                'stored_sha256':hashlib.sha256(stored).hexdigest(),
                'original_bytes':len(raw),'stored_bytes':len(stored),
                'credential_redactions':count,'original_bytes_fully_retained':count==0}

    def save(self):
        try:
            data=json.dumps(self.record,ensure_ascii=False,indent=2,allow_nan=False).encode()
            write_private_bytes(self.path,data)
        except AuditStorageError:raise
        except (ValueError,TypeError) as exc:raise AuditStorageError('PRIVATE_AUDIT_WRITE_FAILED') from exc

    def received(self,response):
        self.record.update(state='HTTP_RECEIVED',finished_at=datetime.now(timezone.utc).isoformat(),
                           response={'status_code':response.status_code,**self.body(response.content)})
        self.save()

    def failed(self,exc):
        self.record.update(state='CANCELLED' if isinstance(exc,asyncio.CancelledError) else 'TRANSPORT_ERROR',finished_at=datetime.now(timezone.utc).isoformat(),
                           transport_error_type=type(exc).__name__)
        self.save()


def export_provider_audit(source,output,*,job_id=None,run_id=None):
    """Export only a chosen job/run's real records, never manufacture facts."""
    if not job_id and not run_id:raise ValueError('导出必须指定任务编号或验证运行编号')
    source=Path(source);output=Path(output)
    info=source.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o700 or info.st_uid!=os.geteuid():
        raise AuditStorageError('PRIVATE_AUDIT_DIRECTORY_REQUIRED')
    if output.exists() or output.is_symlink():raise ValueError('导出目录已存在，不能覆盖原件')
    selected=[]
    for path in sorted(source.glob('CALL_*.json')):
        fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
        with os.fdopen(fd,'rb') as stream:
            info=os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o600 or info.st_nlink!=1 or info.st_uid!=os.geteuid():
                raise AuditStorageError('PRIVATE_AUDIT_FILE_REQUIRED')
            raw=stream.read()
        record=json.loads(raw)
        if record.get('format')!='private-provider-http-1' or record.get('call_id')!=path.stem or not re.fullmatch(r'CALL_[0-9a-f]{32}',path.stem):
            raise ValueError('审计文件格式或调用编号不一致')
        metadata=record['metadata']
        if job_id and metadata.get('job_id')!=job_id:continue
        if run_id and metadata.get('run_id')!=run_id:continue
        if record['state'] not in {'STARTED','HTTP_RECEIVED','TRANSPORT_ERROR','CANCELLED'}:
            raise ValueError('审计调用状态未知')
        if record['state']=='HTTP_RECEIVED' and (not isinstance(record.get('response'),dict)
                or type(record['response'].get('status_code')) is not int or not 100<=record['response']['status_code']<=599):
            raise ValueError('已接收调用缺少有效HTTP响应')
        for body in (record['request'],record.get('response')):
            if body is None:continue
            content=base64.b64decode(body['body_base64'],validate=True)
            if hashlib.sha256(content).hexdigest()!=body['stored_sha256'] or len(content)!=body['stored_bytes']:
                raise ValueError('审计正文指纹不匹配')
            if body['original_bytes_fully_retained'] and (body['original_sha256']!=body['stored_sha256'] or body['original_bytes']!=body['stored_bytes']):
                raise ValueError('未脱敏正文的原始指纹不一致')
        selected.append((path.name,raw,record))
    if not selected:raise ValueError('未找到所选任务或运行的调用记录')
    output.mkdir(mode=0o700,parents=True,exist_ok=False)
    inputs=[];outputs=[];files=[]
    for name,raw,record in selected:
        write_private_bytes(output/'provider_calls'/name,raw)
        files.append({'name':name,'sha256':hashlib.sha256(raw).hexdigest(),'state':record['state'],
                      'role':record['metadata']['role']})
        if record['metadata']['role'] in {'extract','repair'}:
            inputs.append({'call_id':record['call_id'],'metadata':record['metadata'],'request':record['request']})
            outputs.append({'call_id':record['call_id'],'state':record['state'],'response':record.get('response')})
    manifest={'format':'private-provider-export-1','selected_job_id':job_id,'selected_run_id':run_id,
        'calls':len(selected),'http_received':sum(r['state']=='HTTP_RECEIVED' for _,_,r in selected),
        'pending':sum(r['state']=='STARTED' for _,_,r in selected),'files':files,
        'scope':'actual HTTP attempt records only; cache hits are not new HTTP calls',
        'job_completion_verified':False,
        'semantic_validation':'NOT_ASSERTED','validated_facts_exported':False,
        'clinical_availability_verified':False}
    for name,value in [('04_extract_input.json',{'calls':inputs}),('04_extract_output.json',{'calls':outputs}),
                       ('04_provider_call_manifest.json',manifest)]:
        write_private_bytes(output/name,json.dumps(value,ensure_ascii=False,indent=2).encode())
    return manifest
