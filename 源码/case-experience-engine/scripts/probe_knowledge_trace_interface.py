"""Check whether the upstream trace-capable knowledge interface is accessible."""
import json
from urllib.error import HTTPError
from urllib.request import Request,ProxyHandler,build_opener
from dotenv import dotenv_values

config=dotenv_values('/data/sepsis_ai/sepsis_ai_back/.env')
base=(config.get('KNOWLEDGE_BASE_SERVICE_URL') or 'http://127.0.0.1:8000').rstrip('/')
key=config.get('KNOWLEDGE_BASE_API_KEY') or config.get('KNOWLEDGE_API_KEY')
headers={'Content-Type':'application/json'}
if key:
    headers['X-API-Key']=key
body={'question':'脓毒症风险评估的证据出处、版本和适用条件是什么？',
      'enable_refinement':False,'enable_reflection':False,'include_kb_snapshot':True}
opener=build_opener(ProxyHandler({}))
try:
    with opener.open(Request(base+'/api/query',json.dumps(body).encode(),headers),timeout=45) as response:
        result=json.load(response)
        # Retain only structure. No answer or source text is exported.
        print(json.dumps({'http':response.status,'credential_configured':bool(key),
            'top_level_keys':sorted(result) if isinstance(result,dict) else [],
            'nested_keys':{name:sorted(value) for name,value in result.items()
                           if isinstance(value,dict)} if isinstance(result,dict) else {}}))
except HTTPError as exc:
    print(json.dumps({'http':exc.code,'credential_configured':bool(key)}))
except Exception as exc:
    print(json.dumps({'error_type':type(exc).__name__,'credential_configured':bool(key)}))
