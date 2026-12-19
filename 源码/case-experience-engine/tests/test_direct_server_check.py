import importlib.util
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location('direct_check',
    Path(__file__).resolve().parents[1] / 'scripts/direct_server_check.py')
direct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(direct)


@pytest.mark.parametrize('operation', ['execute', 'upload_file'])
def test_connection_error_does_not_expose_transport_buffer_or_credentials(monkeypatch, operation):
    closed = []

    class FailedConnection:
        def expect(self, *args, **kwargs):
            raise direct.pexpect.TIMEOUT('transport buffer contains private-secret and private-user')

        def isalive(self):
            return False

        def close(self, **kwargs):
            closed.append(True)

    monkeypatch.setattr(direct, 'dotenv_values', lambda path: {
        'CE_SSH_USER': 'private-user', 'CE_SSH_HOST': 'test.invalid',
        'CE_SSH_PASSWORD': 'private-secret'})
    monkeypatch.setattr(direct.pexpect, 'spawn', lambda *args, **kwargs: FailedConnection())
    with pytest.raises(RuntimeError) as captured:
        if operation == 'execute':
            direct.execute('print("read-only")')
        else:
            direct.upload_file('source', 'destination')
    assert 'private-secret' not in str(captured.value)
    assert 'private-user' not in str(captured.value)
    assert 'TIMEOUT' in str(captured.value)
    assert captured.value.__suppress_context__ is True
    assert closed == [True]
