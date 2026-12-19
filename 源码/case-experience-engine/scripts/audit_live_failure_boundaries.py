"""Verify public API failure boundaries concurrently without generating clinical answers."""
import asyncio
import json
from uuid import uuid4

import httpx

async def main():
    base='http://127.0.0.1:8776'
    common={'query_patient_id':'SYNTHETIC_BOUNDARY','query_anchor_time':'2026-01-01T00:00:00+08:00',
        'doctor_question':'工程边界检查','current_patient_key_context':{'patient_summary':'合成资料'},
        'use_case':True}
    cases=[
        ('strict_summary',{**common,'analysis_scope':'strict_historical'},200,'FAILED'),
        ('future_context',{**common,'use_case':False,'current_patient_key_context':{
            'patient_summary':'[DOC 2028-01-01T00:00:00+08:00 后续]\n合成后补资料'}},200,'FAILED'),
        ('oversized_body',{**common,'doctor_question':'数据'*70000},413,None)]
    async with httpx.AsyncClient(trust_env=False,timeout=15) as client:
        async def run(name,body,status,expected):
            body['request_id']='BOUNDARY_'+uuid4().hex
            response=await client.post(base+'/case-experience/v1/answer',json=body)
            result=response.json()
            passed=response.status_code==status and (expected is None or
                (result.get('status')==expected and result.get('answer') is None))
            return {'test':name,'http':response.status_code,'status':result.get('status'),
                'has_answer':bool(result.get('answer')),'passed':passed}
        results=await asyncio.gather(*(run(*case) for case in cases))
    return {'scope':'public live API invalid input boundaries','results':results,
        'all_passed':all(row['passed'] for row in results)}
print(json.dumps(asyncio.run(main()),indent=2))
