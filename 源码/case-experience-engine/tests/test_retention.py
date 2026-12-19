from datetime import datetime,timezone
import json
import os
import sqlite3
import stat

import pytest

from case_experience import retention

BEFORE='2020-01-01T00:00:00+00:00'
OLD=datetime(2001,1,1,tzinfo=timezone.utc).timestamp()


def saved(root,name,**options):
    directory=root/(name+'_'+'a'*12);directory.mkdir(parents=True)
    def write(filename,value):
        (directory/filename).write_text(json.dumps(value))
    write('manifest.json',{'trace_id':directory.name,'timestamp':'2001-01-01T00:00:00+00:00'})
    write('00_question.json',{'use_case':True} if options.get('answer') else {})
    write('response.json',{'trace_id':directory.name,'status':'NO_USABLE_CASE'})
    if options.get('answer') and not options.get('unfinished'):
        write('answer_response.json',{'trace_id':directory.name,'status':'READY','answer':'synthetic'})
    if options.get('pinned'):(directory/'retention_keep').touch()
    if options.get('evidence'):write('run_manifest.json',{'acceptance':'NOT_ESTABLISHED'})
    for file in directory.iterdir():os.utime(file,(OLD,OLD))
    return directory


def test_preview_preserves_recent_unfinished_pinned_evidence_and_unknown_directories(tmp_path):
    root=tmp_path/'runs'
    old=saved(root,'old');answer=saved(root,'answer',answer=True)
    saved(root,'active',answer=True,unfinished=True)
    saved(root,'pinned',pinned=True);saved(root,'evidence',evidence=True)
    recent=saved(root,'recent');(recent/'new.json').write_text('{}')
    (root/'unknown').mkdir()
    plan=retention.plan_retention(root,BEFORE)
    assert {item['trace_id'] for item in plan['candidates']}=={old.name,answer.name}
    assert plan['mode']=='PREVIEW_ONLY' and plan['secure_erasure'] is False
    assert all(path.exists() for path in [old,answer,recent])
    assert plan['skipped']['pinned_or_exported_evidence']==2


def test_apply_removes_only_reviewed_runs_and_their_metrics_rows(tmp_path):
    root=tmp_path/'runs';old=saved(root,'old');pinned=saved(root,'pinned',pinned=True)
    metrics=root/'metrics.sqlite3'
    with sqlite3.connect(metrics) as database:
        database.execute('CREATE TABLE metrics(trace_id TEXT PRIMARY KEY,status TEXT)')
        database.executemany('INSERT INTO metrics VALUES (?,?)',[(old.name,'READY'),(pinned.name,'READY')])
    result=retention.apply_retention(root,retention.plan_retention(root,BEFORE))
    assert not old.exists() and pinned.exists()
    with sqlite3.connect(metrics) as database:
        assert database.execute('SELECT trace_id FROM metrics').fetchall()==[(pinned.name,)]
    receipt=json.loads(open(result['receipt']).read())
    assert result['deleted_count']==1 and receipt['status']=='COMPLETE' and receipt['pending']==[]
    assert stat.S_IMODE(os.stat(result['receipt']).st_mode)==0o600
    assert stat.S_IMODE(metrics.stat().st_mode)==0o600


@pytest.mark.parametrize('change',['new_content','pin','export'])
def test_changed_or_pinned_run_aborts_whole_plan_before_removing_anything(tmp_path,change):
    root=tmp_path/'runs';first=saved(root,'first');second=saved(root,'second')
    plan=retention.plan_retention(root,BEFORE)
    file={'new_content':'new.json','pin':'retention_keep','export':'run_manifest.json'}[change]
    (second/file).write_text('{}')
    with pytest.raises(ValueError,match='变化|无效'):
        retention.apply_retention(root,plan)
    assert first.exists() and second.exists()


@pytest.mark.parametrize('unsafe',['symlink','hardlink','subdirectory'])
def test_preview_rejects_links_and_unrecognized_nested_content(tmp_path,unsafe):
    root=tmp_path/'runs';directory=saved(root,'unsafe')
    outside=tmp_path/'outside';outside.write_text('preserve')
    if unsafe=='symlink':(directory/'link').symlink_to(outside)
    elif unsafe=='hardlink':os.link(outside,directory/'link')
    else:(directory/'nested').mkdir()
    assert retention.plan_retention(root,BEFORE)['candidate_count']==0
    assert outside.read_text()=='preserve'


@pytest.mark.parametrize('change',['root','trace_id'])
def test_tampered_plan_cannot_delete_other_paths(tmp_path,change):
    root=tmp_path/'runs';directory=saved(root,'old')
    plan=retention.plan_retention(root,BEFORE)
    if change=='root':plan['root']=str(tmp_path)
    else:plan['candidates'][0]['trace_id']='../outside'
    with pytest.raises(ValueError):retention.apply_retention(root,plan)
    assert directory.exists()


@pytest.mark.parametrize('before',['2020-01-01T00:00:00','9999-01-01T00:00:00+00:00'])
def test_cutoff_needs_timezone_and_cannot_be_future(tmp_path,before):
    with pytest.raises(ValueError):retention.plan_retention(tmp_path,before)


def test_symlinked_metrics_aborts_without_deleting_runs(tmp_path):
    root=tmp_path/'runs';directory=saved(root,'old')
    outside=tmp_path/'outside';outside.write_text('preserve')
    (root/'metrics.sqlite3').symlink_to(outside)
    with pytest.raises(ValueError):retention.apply_retention(root,retention.plan_retention(root,BEFORE))
    assert directory.exists() and outside.read_text()=='preserve'


def test_removal_failure_keeps_partial_receipt_and_restores_remaining_directory(tmp_path,monkeypatch):
    root=tmp_path/'runs';directory=saved(root,'old')
    def fail(*args,**kwargs):raise OSError('synthetic failure')
    monkeypatch.setattr(retention.shutil,'rmtree',fail)
    with pytest.raises(OSError):retention.apply_retention(root,retention.plan_retention(root,BEFORE))
    assert directory.exists()
    receipt=json.loads(next(root.glob('retention_receipt_*.json')).read_text())
    assert receipt['status']=='PARTIAL_FAILURE' and receipt['active_trace']==directory.name
    assert receipt['pending']==[directory.name] and receipt['deleted']==[]
