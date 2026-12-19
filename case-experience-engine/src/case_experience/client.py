"""Opt-in integration helper; it does not alter any existing application."""
import asyncio
import httpx
from time import monotonic
from .models import BuildRequest, BuildResponse, PlanResponse


class ExperienceClient:
    def __init__(self,base_url,client=None,allow_demo=False,*,recall_timeout_ms=0):
        self.base=base_url.rstrip('/');self.client=client;self.allow_demo=allow_demo
        if recall_timeout_ms < 0:
            raise ValueError('recall_timeout_ms must be nonnegative')
        self.recall_timeout_ms=recall_timeout_ms

    async def prepare(self,request: BuildRequest,timeout_ms=15000):
        owned=self.client is None
        client=self.client or httpx.AsyncClient(trust_env=False)
        try:
            async with asyncio.timeout(timeout_ms/1000):
                r=await client.post(self.base+'/case-experience/v1/plan',json=request.model_dump(mode='json'),
                    timeout=timeout_ms/1000)
                r.raise_for_status();response=PlanResponse.model_validate(r.json())
                if response.request_id!=request.request_id or (response.mode=='demo' and not self.allow_demo):
                    return None
                return response
        except (httpx.HTTPError,TimeoutError,ValueError,KeyError):
            return None
        finally:
            if owned:await client.aclose()

    async def build(self,request: BuildRequest,timeout_ms=15000):
        http_budget=(timeout_ms+self.recall_timeout_ms)/1000
        owned=self.client is None
        client=self.client or httpx.AsyncClient(trust_env=False)
        try:
            async with asyncio.timeout(http_budget):
                r=await client.post(self.base+'/case-experience/v1/build',json=request.model_dump(mode='json'),
                    timeout=http_budget)
                r.raise_for_status();response=BuildResponse.model_validate(r.json())
                if response.request_id!=request.request_id or (response.mode=='demo' and not self.allow_demo):
                    return None
                if response.status=='READY' and response.case_useful and response.case_experience_bundle and response.case_experience_bundle.case_useful:
                    return response.case_experience_bundle.model_dump(mode='json')
                return None
        except (httpx.HTTPError,TimeoutError,ValueError,KeyError):
            return None
        finally:
            if owned: await client.aclose()


async def answer_with_optional_experience(request, fixed_knowledge_task, final_reasoner, experience_client, timeout_ms=15000):
    """Run knowledge retrieval and planning concurrently; resume with real knowledge.

    final_reasoner is the caller's existing async function; its exceptions remain
    visible, while experience failures cannot block the baseline path.
    """
    started=monotonic()
    async def optional_plan():
        try:
            return await experience_client.prepare(request,timeout_ms=timeout_ms)
        except Exception:
            return None
    tasks=[asyncio.create_task(fixed_knowledge_task()),asyncio.create_task(optional_plan())]
    try:
        knowledge,plan=await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    experience=None
    remaining=int(timeout_ms-(monotonic()-started)*1000)
    if plan is not None and plan.status=='PLANNED' and plan.plan_token and remaining>0:
        try:
            # Validation is intentional: oversized or incompatible knowledge only
            # disables optional experience; baseline still receives its original value.
            prepared=BuildRequest.model_validate({**request.model_dump(),'fixed_knowledge':knowledge,
                'plan_token':plan.plan_token,'timeout_ms':remaining})
            experience=await experience_client.build(prepared,timeout_ms=remaining)
        except Exception:
            experience=None
    payload={'USER_REQUEST':request.doctor_question,'CURRENT_PATIENT':request.current_patient_key_context.model_dump(mode='json'),
             'FIXED_KNOWLEDGE':knowledge}
    if experience is not None:
        payload['CASE_EXPERIENCE']=experience
    return await final_reasoner(payload)
