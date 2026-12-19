"""Explicit, reviewable retention for completed operational traces.

No retention period or scheduled deletion is implied. Exported evidence and
manually pinned runs are retained. This is logical deletion, not secure erasure.
"""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from uuid import uuid4

from .private_io import private_descriptor,write_private_text

TRACE_NAME=re.compile(r'^[A-Za-z0-9_-]{1,80}_[a-f0-9]{12}$')
TERMINAL={'READY','UNVERIFIED','FAILED','NO_USABLE_CASE','NOT_NEEDED','TIMEOUT','PARTIAL','SKIPPED'}


def _root(path):
    path=Path(path).absolute()
    if path.is_symlink() or not path.is_dir() or path.parent==path:
        raise ValueError('必须指定现有的独立运行日志目录')
    return path.resolve()


def _snapshot(directory):
    """Flat regular files only; refuse links and unrecognized nested content."""
    files={}
    latest=0
    for path in sorted(directory.iterdir()):
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:
            raise ValueError('运行目录含链接、子目录或特殊文件')
        files[path.name]={'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                         'size':info.st_size,'mtime_ns':info.st_mtime_ns}
        latest=max(latest,info.st_mtime_ns)
    return files,latest


def _inspect(directory,cutoff_ns):
    if directory.is_symlink() or not TRACE_NAME.fullmatch(directory.name):
        return None,'unrecognized_or_linked_directory'
    if not directory.is_dir():return None,'not_a_directory'
    if any((directory/name).exists() or (directory/name).is_symlink()
           for name in ['retention_keep','run_manifest.json']):
        return None,'pinned_or_exported_evidence'
    try:
        files,latest=_snapshot(directory)
        if latest>=cutoff_ns:return None,'recent'
        manifest=json.loads((directory/'manifest.json').read_text())
        if manifest.get('trace_id')!=directory.name:
            return None,'trace_identity_mismatch'
        created=datetime.fromisoformat(manifest['timestamp'])
        if created.tzinfo is None:return None,'unknown_created_time'
        if created.timestamp()*1_000_000_000>=cutoff_ns:return None,'recent'
        original_path=directory/'00_original_question.json'
        question=json.loads((original_path if original_path.exists() else directory/'00_question.json').read_text())
        workflow=directory/'workflow.json'
        if workflow.exists() and json.loads(workflow.read_text()).get('name')=='cross_check':
            response_path=directory/'cross_check_response.json'
        elif 'use_case' in question:
            response_path=directory/'answer_response.json'
        else:
            response_path=directory/'response.json'
        response=json.loads(response_path.read_text())
        if response.get('trace_id')!=directory.name or response.get('status') not in TERMINAL:
            return None,'unfinished_or_identity_mismatch'
        return {'trace_id':directory.name,'files':files,
                'bytes':sum(item['size'] for item in files.values()),'latest_mtime_ns':latest},None
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return None,'unreadable_unfinished_or_unsafe'


def plan_retention(root,before):
    root=_root(root)
    cutoff=datetime.fromisoformat(before) if isinstance(before,str) else before
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError('清理截止时间必须带时区')
    if cutoff>datetime.now(timezone.utc):raise ValueError('清理截止时间不能在未来')
    skipped=Counter();candidates=[]
    for directory in sorted(root.iterdir()):
        if not directory.is_dir() and not directory.is_symlink():continue
        item,reason=_inspect(directory,int(cutoff.timestamp()*1_000_000_000))
        if item:candidates.append(item)
        else:skipped[reason]+=1
    return {'version':1,'root':str(root),'before':cutoff.isoformat(),
        'created_at':datetime.now(timezone.utc).isoformat(),'candidates':candidates,
        'candidate_count':len(candidates),'candidate_bytes':sum(item['bytes'] for item in candidates),
        'skipped':dict(skipped),'scope':'completed operational traces and their metrics rows',
        'mode':'PREVIEW_ONLY','secure_erasure':False}


def apply_retention(root,plan):
    """Apply a saved reviewed plan; callers explicitly authorize this operation."""
    root=_root(root)
    if plan.get('version')!=1 or plan.get('root')!=str(root):
        raise ValueError('清理计划与日志目录不一致')
    current=plan_retention(root,plan['before'])
    current_by_id={item['trace_id']:item for item in current['candidates']}
    candidates=plan.get('candidates',[])
    ids=[item['trace_id'] for item in candidates]
    if len(set(ids))!=len(ids) or any(current_by_id.get(item['trace_id'])!=item for item in candidates):
        raise ValueError('运行资料已变化或计划无效，请重新预览')
    metrics=root/'metrics.sqlite3'
    if metrics.is_symlink() or (metrics.exists() and (not metrics.is_file() or metrics.stat().st_nlink!=1)):
        raise ValueError('统计数据库路径不安全')
    receipt_path=root/('retention_receipt_'+uuid4().hex+'.json')
    receipt={'started_at':datetime.now(timezone.utc).isoformat(),
        'plan_sha256':hashlib.sha256(json.dumps(plan,sort_keys=True).encode()).hexdigest(),
        'deleted':[],'pending':list(ids),'status':'STARTED','secure_erasure':False}
    def save():
        write_private_text(receipt_path,json.dumps(receipt,ensure_ascii=False,indent=2)+'\n')
    save()
    try:
        for item in candidates:
            directory=root/item['trace_id']
            # Recheck immediately before removal. Exporting/pinning in between
            # preview and apply must prevent deletion of that run.
            checked,_=_inspect(directory,int(datetime.fromisoformat(plan['before']).timestamp()*1_000_000_000))
            if checked!=item:raise ValueError('运行资料已变化，停止清理')
            receipt['active_trace']=item['trace_id'];save()
            tombstone=root/('.retention-deleting-'+uuid4().hex)
            directory.rename(tombstone)
            try:
                if _snapshot(tombstone)[0]!=item['files']:
                    raise ValueError('运行资料在清理时变化，已恢复')
            except BaseException:
                tombstone.rename(directory)
                raise
            try:
                shutil.rmtree(tombstone)
            except BaseException:
                if tombstone.exists():tombstone.rename(directory)
                raise
            receipt['deleted'].append(item['trace_id']);receipt['pending'].remove(item['trace_id']);save()
        if metrics.exists() and ids:
            with private_descriptor(metrics):pass
            with sqlite3.connect(metrics,timeout=10) as database:
                exists=database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metrics'").fetchone()
                if exists:
                    database.executemany('DELETE FROM metrics WHERE trace_id=?',[(identifier,) for identifier in ids])
        receipt.pop('active_trace',None)
        receipt.update(status='COMPLETE',finished_at=datetime.now(timezone.utc).isoformat())
        save()
        return {'status':'COMPLETE','deleted_count':len(receipt['deleted']),
                'receipt':str(receipt_path),'secure_erasure':False}
    except BaseException as exc:
        receipt.update(status='PARTIAL_FAILURE',error_type=type(exc).__name__)
        save()
        raise
