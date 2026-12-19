import logging
import sys

from fastapi import FastAPI
import pytest
from uvicorn.logging import AccessFormatter

from clinical_matcher.safe_logging import install_safe_access_logging


def app():
    service=FastAPI()
    @service.get('/_privacy-test/patients/{patient_id}')
    def patient(patient_id:str):return {}
    install_safe_access_logging(service)
    return service


def render(args,msg='raw SYNTHETIC_SECRET'):
    record=logging.LogRecord('uvicorn.access',logging.INFO,'',1,msg,args,
        (ValueError,ValueError('SYNTHETIC_SECRET'),None))
    record.stack_info='SYNTHETIC_SECRET'
    assert logging.getLogger('uvicorn.access').filter(record)
    return AccessFormatter(fmt='%(client_addr)s - "%(request_line)s" %(status_code)s',use_colors=False).format(record)


def test_query_dynamic_id_and_proxy_client_are_not_copied_to_access_log():
    app()
    output=render(('SYNTHETIC_SECRET','GET',
        '/_privacy-test/patients/%53YNTHETIC_PATIENT?token=SYNTHETIC_SECRET&patient_id=SYNTHETIC_PATIENT',
        '1.1',200))
    assert 'SYNTHETIC' not in output and 'token=' not in output and '?' not in output
    assert '/_privacy-test/patients/{patient_id}' in output and 'GET' in output and '200' in output


@pytest.mark.parametrize('args',[
    ('SYNTHETIC_SECRET','GET','/unregistered-SYNTHETIC_PATIENT?token=SYNTHETIC_SECRET','1.1',404),
    ('SYNTHETIC_SECRET',),
])
def test_unknown_paths_or_changed_log_shapes_never_fall_back_to_raw_message(args):
    app()
    output=render(args)
    assert 'SYNTHETIC' not in output and '<unmatched>' in output


def test_multiple_apps_share_one_filter_and_keep_registered_route_templates():
    app();other=FastAPI()
    @other.get('/_privacy-test/results/{result_id}')
    def result(result_id:str):return {}
    install_safe_access_logging(other);install_safe_access_logging(other)
    logger=logging.getLogger('uvicorn.access')
    assert logger.filters.count(logger._clinical_access_filter)==1
    for target,template in [('/_privacy-test/patients/SYNTHETIC_PATIENT','/_privacy-test/patients/{patient_id}'),
                            ('/_privacy-test/results/SYNTHETIC_PATIENT','/_privacy-test/results/{result_id}')]:
        output=render(('SYNTHETIC_SECRET','GET',target,'1.1',200))
        assert template in output and 'SYNTHETIC' not in output


@pytest.mark.parametrize(('message','args'),[
    ('%s - "WebSocket %s" [accepted]',('SYNTHETIC_SECRET','/_privacy-test/patients/SYNTHETIC_PATIENT?token=SYNTHETIC_SECRET')),
    ('%s - "WebSocket %s" 403',('SYNTHETIC_SECRET','/_privacy-test/patients/SYNTHETIC_PATIENT?token=SYNTHETIC_SECRET')),
    ('%s - "WebSocket %s" %d',('SYNTHETIC_SECRET','/_privacy-test/patients/SYNTHETIC_PATIENT?token=SYNTHETIC_SECRET',401)),
])
def test_websocket_urls_are_masked_in_runtime_logger(message,args):
    app()
    record=logging.LogRecord('uvicorn.error',logging.INFO,'',1,message,args,None)
    assert logging.getLogger('uvicorn.error').filter(record)
    text=logging.Formatter('%(message)s').format(record)
    assert 'SYNTHETIC' not in text and 'token=' not in text
    assert '/_privacy-test/patients/{patient_id}' in text


def test_runtime_exception_keeps_type_and_frames_without_patient_value():
    app()
    try:
        raise ValueError('SYNTHETIC_PATIENT_VALUE')
    except ValueError:
        record=logging.LogRecord('uvicorn.error',logging.ERROR,'',1,'Exception in ASGI application',(),sys.exc_info())
    assert logging.getLogger('uvicorn.error').filter(record)
    text=logging.Formatter('%(message)s').format(record)
    assert 'ValueError' in text and 'test_safe_logging.py' in text
    assert 'SYNTHETIC' not in text and record.exc_info is None
