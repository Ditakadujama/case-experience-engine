"""Execute an inspection script through the configured direct SSH connection.

Credentials are read from .env, never passed as arguments or logged. No proxy,
jump host, SSH config, or forwarding is used by the client.
The remote script's stdout must contain only non-sensitive audit results.
"""
import argparse
import base64
import os
from pathlib import Path
import shlex
import sys
from uuid import uuid4

from dotenv import dotenv_values
import pexpect


def execute(script, timeout=60):
    config = dotenv_values(Path(__file__).resolve().parents[1] / '.env')
    env = {key: value for key, value in os.environ.items()
           if key.lower() not in {'all_proxy', 'http_proxy', 'https_proxy', 'ftp_proxy'}}
    args = ['-F', '/dev/null', '-o', 'ProxyCommand=none', '-o', 'ProxyJump=none',
            '-o', 'ClearAllForwardings=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'ConnectTimeout=15', '-o', 'PubkeyAuthentication=no',
            '-p', config.get('CE_SSH_PORT', '2222'),
            config['CE_SSH_USER'] + '@' + config['CE_SSH_HOST']]
    child = pexpect.spawn('ssh', args, env=env, encoding='utf-8', timeout=timeout)
    prompt = r'(?m)[^\r\n]*[#$] '
    try:
        state = child.expect([r'(?i)password:', prompt, pexpect.EOF, pexpect.TIMEOUT])
        if state == 0:
            child.sendline(config['CE_SSH_PASSWORD'])
            child.expect(prompt)
        elif state != 1:
            raise RuntimeError('Direct SSH connection failed before login')
        child.sendline('stty -echo')
        child.expect(prompt)
        token = uuid4().hex
        # Capture and frame stdout so terminal wrapping/partial reads do not
        # silently truncate an audit. Exception messages can contain secrets.
        wrapper = "import contextlib,io,base64\nbuf=io.StringIO()\ntry:\n with contextlib.redirect_stdout(buf):\n  exec(base64.b64decode(%r))\nexcept Exception as exc:\n buf.write('CHECK_FAILED: '+type(exc).__name__)\nprint(%r+base64.b64encode(buf.getvalue().encode()).decode()+%r,flush=True)" % (
            base64.b64encode(script.encode()).decode(), 'BEGIN_' + token, 'END_' + token)
        encoded = base64.b64encode(wrapper.encode()).decode()
        command = 'import base64;exec(base64.b64decode(%r))' % encoded
        if len(command.encode()) > 120000:
            raise ValueError('Remote script too large for inline execution; upload it first')
        child.sendline('/data/case-experience-engine/.venv/bin/python -c ' + shlex.quote(command))
        child.expect('BEGIN_' + token + r'([A-Za-z0-9+/=\r\n]*)END_' + token)
        return base64.b64decode(child.match.group(1)).decode()
    except Exception as exc:
        raise RuntimeError('Direct SSH operation failed: '+type(exc).__name__) from None
    finally:
        if child.isalive():
            child.sendline('exit')
        child.close(force=True)


def upload_file(local_path,remote_path,timeout=60):
    """Upload one file by direct SFTP; credentials never enter argv or logs."""
    config=dotenv_values(Path(__file__).resolve().parents[1]/'.env')
    env={k:v for k,v in os.environ.items() if k.lower() not in {'all_proxy','http_proxy','https_proxy','ftp_proxy'}}
    args=['-F','/dev/null','-o','ProxyCommand=none','-o','ProxyJump=none',
          '-o','ClearAllForwardings=yes','-o','StrictHostKeyChecking=yes',
          '-o','ConnectTimeout=15','-o','PubkeyAuthentication=no',
          '-P',config.get('CE_SSH_PORT','2222'),config['CE_SSH_USER']+'@'+config['CE_SSH_HOST']]
    child=pexpect.spawn('sftp',args,env=env,encoding='utf-8',timeout=timeout,echo=False)
    try:
        state=child.expect([r'(?i)password:',r'sftp> ',pexpect.EOF,pexpect.TIMEOUT])
        if state==0:
            child.sendline(config['CE_SSH_PASSWORD']);child.expect(r'sftp> ')
        elif state!=1:raise RuntimeError('Direct SFTP connection failed')
        for path in (str(local_path),str(remote_path)):
            if any(c in path for c in '\n\r"\\'):raise ValueError('Unsupported transfer path')
        child.sendline(f'put "{local_path}" "{remote_path}"')
        child.expect(r'sftp> ')
        if any(word in child.before.lower() for word in ['failure','permission denied','not found','no such file']):
            raise RuntimeError('Direct upload failed')
    except Exception as exc:
        raise RuntimeError('Direct SFTP operation failed: '+type(exc).__name__) from None
    finally:
        if child.isalive():child.sendline('bye')
        child.close(force=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('script', type=Path)
    parser.add_argument('--timeout', type=int, default=60)
    args = parser.parse_args()
    try:
        print(execute(args.script.read_text(), args.timeout), end='')
    except Exception as exc:
        print('Direct server check failed: ' + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
