import base64
import hashlib
import json
import stat
import sys

import httpx
import pytest

from clinical_matcher.provider_audit import PrivateProviderAudit,export_provider_audit


def seed(root,job='J1',received=True):
    request=httpx.Request('POST','https://synthetic.invalid/v1',json={'synthetic_private_input':job})
    audit=PrivateProviderAudit(root,{'job_id':job,'run_id':'RUN1','role':'extract'},request)
    if received:audit.received(httpx.Response(200,content=b'SYNTHETIC_NON_JSON_RESPONSE'))
    return audit


def test_export_preserves_exact_selected_records_without_recomputing_outputs(tmp_path):
    source=tmp_path/'audit';first=seed(source);seed(source,'J2')
    before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}
    output=tmp_path/'export';manifest=export_provider_audit(source,output,job_id='J1')
    assert manifest['calls']==1 and manifest['http_received']==1 and manifest['pending']==0
    assert not manifest['validated_facts_exported'] and not manifest['clinical_availability_verified']
    assert manifest['semantic_validation']=='NOT_ASSERTED'
    assert not manifest['job_completion_verified']
    assert (output/'provider_calls'/first.path.name).read_bytes()==first.path.read_bytes()
    inputs=json.loads((output/'04_extract_input.json').read_text())['calls']
    assert json.loads(base64.b64decode(inputs[0]['request']['body_base64']))=={'synthetic_private_input':'J1'}
    outputs=json.loads((output/'04_extract_output.json').read_text())['calls']
    assert base64.b64decode(outputs[0]['response']['body_base64'])==b'SYNTHETIC_NON_JSON_RESPONSE'
    assert before=={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}
    for p in [output,*output.rglob('*')]:
        assert stat.S_IMODE(p.stat().st_mode)==(0o700 if p.is_dir() else 0o600)


def test_export_marks_pending_attempt_without_fabricating_a_response(tmp_path):
    source=tmp_path/'audit';seed(source,received=False)
    output=tmp_path/'export';manifest=export_provider_audit(source,output,run_id='RUN1')
    assert manifest['pending']==1 and manifest['http_received']==0
    assert json.loads((output/'04_extract_output.json').read_text())['calls'][0]['response'] is None


@pytest.mark.parametrize('fault',['body_hash','missing_response'])
def test_corrupted_audit_is_rejected_before_creating_export(tmp_path,fault):
    source=tmp_path/'audit';audit=seed(source);record=json.loads(audit.path.read_text())
    if fault=='body_hash':record['request']['body_base64']='e30='
    else:record.pop('response')
    audit.path.write_text(json.dumps(record))
    output=tmp_path/'export'
    with pytest.raises(ValueError):export_provider_audit(source,output,job_id='J1')
    assert not output.exists()


def test_export_refuses_missing_scope_and_existing_evidence(tmp_path):
    source=tmp_path/'audit';seed(source);output=tmp_path/'export'
    with pytest.raises(ValueError,match='指定任务'):export_provider_audit(source,output)
    output.mkdir();(output/'original.json').write_text('old evidence')
    with pytest.raises(ValueError,match='不能覆盖'):export_provider_audit(source,output,job_id='J1')
    assert (output/'original.json').read_text()=='old evidence'


def test_export_cli_does_not_open_database_or_print_private_bodies(tmp_path,monkeypatch,capsys):
    from clinical_matcher import cli
    source=tmp_path/'audit';seed(source);output=tmp_path/'export'
    def forbidden(*args,**kwargs):raise AssertionError('Filesystem export must not open MySQL')
    monkeypatch.setattr(cli,'Store',forbidden)
    monkeypatch.setattr(sys,'argv',['clinical-matcher','export-provider-audit','--source-dir',str(source),
        '--output',str(output),'--job-id','J1'])
    cli.main();text=capsys.readouterr().out
    assert json.loads(text)['calls']==1
    assert 'synthetic_private_input' not in text and 'SYNTHETIC_NON_JSON_RESPONSE' not in text
