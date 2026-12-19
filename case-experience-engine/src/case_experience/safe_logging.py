"""Keep access logs useful without copying patient IDs or URL secrets."""
import logging
from pathlib import Path
import traceback
from urllib.parse import unquote

METHODS={'GET','POST','PUT','PATCH','DELETE','HEAD','OPTIONS','CONNECT','TRACE'}
VERSIONS={'1.0','1.1','2','2.0','3','3.0'}
WS_MESSAGES={'%s - "WebSocket %s" [accepted]':2,'%s - "WebSocket %s" 403':2,
             '%s - "WebSocket %s" %d':3}


def route_template(logger,target):
    if isinstance(target,str):
        path=unquote(target.split('?',1)[0])
        for name,pattern in list(logger._clinical_route_templates.items()):
            if pattern.fullmatch(path):return name
    return '<unmatched>'


class SafeAccessFilter(logging.Filter):
    def __init__(self,logger):
        super().__init__();self.logger=logger

    def filter(self,record):
        method='UNKNOWN';template='<unmatched>';version='?';status=0
        args=record.args
        if isinstance(args,tuple) and len(args)==5:
            _,raw_method,target,raw_version,raw_status=args
            if isinstance(raw_method,str) and raw_method in METHODS:method=raw_method
            if isinstance(raw_version,str) and raw_version in VERSIONS:version=raw_version
            if isinstance(raw_status,int) and not isinstance(raw_status,bool) and 100<=raw_status<=599:
                status=raw_status
            template=route_template(self.logger,target)
        # Uvicorn's AccessFormatter consumes this exact five-element tuple.
        # Discard raw client/proxy strings as well as URL parameter values.
        record.msg='%s - "%s %s HTTP/%s" %d'
        record.args=('-',method,template,version,status)
        record.exc_info=None;record.exc_text=None;record.stack_info=None
        return True


class SafeRuntimeFilter(logging.Filter):
    def __init__(self,access_logger):
        super().__init__();self.access_logger=access_logger

    def filter(self,record):
        if isinstance(record.msg,str) and record.msg in WS_MESSAGES:
            count=WS_MESSAGES[record.msg]
            if isinstance(record.args,tuple) and len(record.args)==count:
                args=['-',route_template(self.access_logger,record.args[1])]
                if count==3:
                    status=record.args[2]
                    args.append(status if isinstance(status,int) and not isinstance(status,bool) and 100<=status<=599 else 0)
                record.args=tuple(args)
            else:
                record.msg='WebSocket request';record.args=()
        if record.exc_info:
            kind,_,trace=record.exc_info
            frames=[(Path(item.filename).name,item.name,item.lineno)
                    for item in traceback.extract_tb(trace)[-12:]] if trace else []
            record.msg='ASGI runtime exception: %s; frames=%s'
            record.args=(kind.__name__ if isinstance(kind,type) else 'UnknownError',frames)
            record.exc_info=None;record.exc_text=None;record.stack_info=None
        return True


def install_safe_access_logging(app):
    logger=logging.getLogger('uvicorn.access')
    if not hasattr(logger,'_clinical_route_templates'):
        logger._clinical_route_templates={}
    for route in app.routes:
        if hasattr(route,'path_regex') and hasattr(route,'path'):
            logger._clinical_route_templates[route.path]=route.path_regex
    if not hasattr(logger,'_clinical_access_filter'):
        logger._clinical_access_filter=SafeAccessFilter(logger)
    if logger._clinical_access_filter not in logger.filters:
        logger.addFilter(logger._clinical_access_filter)
    errors=logging.getLogger('uvicorn.error')
    if not hasattr(errors,'_clinical_runtime_filter'):
        errors._clinical_runtime_filter=SafeRuntimeFilter(logger)
    if errors._clinical_runtime_filter not in errors.filters:
        errors.addFilter(errors._clinical_runtime_filter)
