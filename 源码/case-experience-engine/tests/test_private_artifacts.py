import json
import os
import sqlite3
import stat

import pytest

from case_experience.audit import Trace
from case_experience.cli import write_json
from case_experience.config import Settings
from case_experience.models import BuildResponse
from case_experience.run_manifest import write_private


@pytest.mark.parametrize('writer',['trace','manifest','cli'])
@pytest.mark.parametrize('symlink',[False,True])
def test_private_writes_tighten_existing_files_and_refuse_symlinks(tmp_path,writer,symlink):
    trace=Trace(tmp_path/'runs','PRIVATE_TEST',Settings(mode='demo'))
    path=trace.path/'artifact.json'
    target=tmp_path/'other.json'
    target.write_text('original')
    if symlink:
        path.symlink_to(target)
    else:
        path.write_text('old data')
        path.chmod(0o644)
    def write():
        if writer=='trace':
            trace.save('artifact',{'text':'新的私有内容'})
        elif writer=='manifest':
            write_private(path,{'text':'新的私有内容'})
        else:
            write_json(path,{'text':'新的私有内容'})
    if symlink:
        with pytest.raises(OSError):
            write()
        assert path.is_symlink() and target.read_text()=='original'
    else:
        write()
        assert stat.S_IMODE(path.stat().st_mode)==0o600
        assert json.loads(path.read_text())=={'text':'新的私有内容'}


@pytest.mark.parametrize('existing',[False,True])
def test_metrics_permissions_and_existing_rows_survive_finish(tmp_path,existing):
    root=tmp_path/'runs'
    trace=Trace(root,'PRIVATE_TEST',Settings(mode='demo'))
    path=root/'metrics.sqlite3'
    if existing:
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE previous (value TEXT)')
            db.execute('INSERT INTO previous VALUES (?)',('keep',))
        path.chmod(0o644)
    response=BuildResponse(request_id='PRIVATE_TEST',trace_id=trace.trace_id,
                           status='NO_USABLE_CASE',mode='demo')
    trace.finish(response)
    assert stat.S_IMODE(path.stat().st_mode)==0o600
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT trace_id FROM metrics').fetchall()==[(trace.trace_id,)]
        if existing:
            assert db.execute('SELECT value FROM previous').fetchall()==[('keep',)]


def test_new_trace_root_is_private_under_permissive_umask(tmp_path):
    previous=os.umask(0)
    try:
        trace=Trace(tmp_path/'new-runs','PRIVATE_TEST',Settings(mode='demo'))
    finally:
        os.umask(previous)
    assert stat.S_IMODE(trace.path.parent.stat().st_mode)==0o700
    assert stat.S_IMODE(trace.path.stat().st_mode)==0o700
    assert stat.S_IMODE((trace.path/'manifest.json').stat().st_mode)==0o600
