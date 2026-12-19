"""Probe candidate HTTP servers with synthetic URL secrets and exceptions.

Only private ephemeral loopback listeners are created. Matcher startup lifespan
is off so this check cannot interrupt jobs belonging to the live service.
"""
import asyncio
import base64
from collections import Counter
import hashlib
from importlib.metadata import version
import io
import json
import logging
import os
from pathlib import Path
import socket
import sys
import threading
import time

sys.path.insert(0,MATCHER_STAGE+'/src')
sys.path.append('/data/clinical-trajectory-matcher/.venv/lib/python3.12/site-packages')
sys.path.insert(0,STAGE+'/src')
import httpx
import uvicorn
from case_experience.app import create_app
from case_experience.config import Settings
from clinical_matcher.app import create_app as create_matcher
from clinical_matcher.config import Settings as MatcherSettings

root=Path(OUTPUT_ROOT)
root.mkdir(mode=0o700,exist_ok=True)
os.umask(0o077);os.chdir('/data/case-experience-engine')
ce=None


async def failure():
    raise ValueError('SYNTHETIC_PHI_EXCEPTION')


services=[]
if SERVICE in ['experience','both']:
    ce=create_app(Settings.load())
    services.append(('experience',ce,'/healthz','/case-experience/v1/context/SYNTHETIC_PHI_PATIENT',
                     '/case-experience/v1/context/{patient_id}'))
if SERVICE in ['matcher','both']:
    matcher=create_matcher(MatcherSettings.load(Path('/data/clinical-trajectory-matcher')))
    services.append(('matcher',matcher,'/api/healthz','/api/results/SYNTHETIC_PHI_PATIENT','/api/results/{result_id}'))
assert services
for _,app,_,_,_ in services:
    app.add_api_route('/_privacy-probe/failure',failure,methods=['GET'])
servers=[];threads=[];sockets=[];statuses=[];ws_statuses=[]
for _,app,_,_,_ in services:
    listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(32)
    config=uvicorn.Config(app,host='127.0.0.1',port=listener.getsockname()[1],
        loop='asyncio',http='h11',log_level='info',access_log=True,lifespan='off')
    servers.append(uvicorn.Server(config));sockets.append(listener)
buffer=io.StringIO();handler=logging.StreamHandler(buffer)
handler.setFormatter(logging.Formatter('%(name)s %(message)s'))
for name in ['uvicorn.access','uvicorn.error']:
    logger=logging.getLogger(name);logger.handlers=[handler];logger.propagate=False
try:
    for server,listener in zip(servers,sockets):
        thread=threading.Thread(target=server.run,kwargs={'sockets':[listener]},daemon=True)
        thread.start();threads.append(thread)
    deadline=time.monotonic()+15
    while not all(server.started for server in servers):
        assert time.monotonic()<deadline and all(thread.is_alive() for thread in threads)
        time.sleep(.05)
    with httpx.Client(trust_env=False,timeout=10) as client:
        for (name,_,health,dynamic,template),listener in zip(services,sockets):
            host,port=listener.getsockname();base=f'http://{host}:{port}'
            for method,target,expected in [('GET',health,200),('HEAD',dynamic,405),
                    ('GET','/unregistered-SYNTHETIC_PHI_PATIENT',404),('GET','/_privacy-probe/failure',500)]:
                response=client.request(method,base+target+'?patient_id=SYNTHETIC_PHI_PATIENT&token=SYNTHETIC_PHI_TOKEN',
                    headers={'X-Forwarded-For':'SYNTHETIC_PHI_CLIENT'})
                assert response.status_code==expected
                statuses.append({'service':name,'method':method,'status':response.status_code})
            with socket.create_connection((host,port),timeout=5) as connection:
                key=base64.b64encode(b'syntheticphi1234').decode()
                handshake=(f'GET /unregistered-SYNTHETIC_PHI_WEBSOCKET?token=SYNTHETIC_PHI_TOKEN HTTP/1.1\r\n'
                    f'Host: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                    f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n')
                connection.sendall(handshake.encode());data=b''
                while b'\r\n' not in data:
                    chunk=connection.recv(2048)
                    assert chunk
                    data+=chunk
                status=int(data.split(b'\r\n',1)[0].split()[1])
                assert status in [400,403,404]
                ws_statuses.append({'service':name,'status':status})
            assert health in buffer.getvalue() and template in buffer.getvalue()
finally:
    for server in servers:server.should_exit=True
    for thread in threads:thread.join(timeout=15)
    for listener in sockets:listener.close()
    if ce:asyncio.run(ce.state.engine.models.client.aclose())
captured=buffer.getvalue()
(root/'captured.private.log').write_text(captured)
assert 'SYNTHETIC_PHI' not in captured and 'patient_id=' not in captured and 'token=' not in captured
assert '<unmatched>' in captured
assert captured.count('ASGI runtime exception:')==len(services)
assert all(not thread.is_alive() for thread in threads)
report={'status':'VERIFIED','http_requests':len(statuses),'responses':statuses,
    'websocket_handshakes':ws_statuses,'runtime_exception_records':len(services),
    'synthetic_sensitive_values_in_logs':False,'listener_threads_stopped':True,
    'uvicorn_version':version('uvicorn'),'raw_patient_requests':False,'model_calls':False,
    'matcher_startup_lifespan_entered':False,'live_service_configuration_changed':False,
    'experience_stage':STAGE,'matcher_stage':MATCHER_STAGE,
    'runner_sha256':hashlib.sha256(Path(RUNNER_PATH).read_bytes()).hexdigest(),
    'scope':'candidate actual HTTP logs and runtime exceptions; original clinical traces and legacy logs not rewritten'}
(root/'summary.json').write_text(json.dumps(report,indent=2))
print(json.dumps(report))
