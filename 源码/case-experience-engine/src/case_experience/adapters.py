import asyncio
from urllib.parse import quote
import httpx
from .models import Timeline
from .temporal import BoundaryError


class ServiceError(RuntimeError):
    def __init__(self,*args,details=None):
        super().__init__(*args)
        self.details=details or {}


class RawTimelineClient:
    def __init__(self, settings, client):
        self.s=settings; self.client=client
        self.limit=asyncio.Semaphore(settings.concurrency)

    async def get(self, case_id):
        if not self.s.raw_api_url:
            raise ServiceError('RAW_API_NOT_CONFIGURED')
        async with self.limit:
            r=await self.client.get(self.s.raw_api_url.rstrip('/')+'/cases/'+quote(case_id,safe='')+'/timeline',
                                    headers={'Authorization':'Bearer '+self.s.raw_api_token} if self.s.raw_api_token else {})
            r.raise_for_status(); timeline=Timeline.model_validate(r.json())
        if timeline.case_id != case_id:
            raise BoundaryError('原始病历 API 返回了其他病例')
        return timeline


class MatcherClient:
    """Reuse the existing matcher; external query documents are never indexed."""
    def __init__(self, settings, client):
        self.base=settings.matcher_url.rstrip('/');self.client=client

    async def catalog(self):
        r=await self.client.get(self.base+'/api/cases');r.raise_for_status();return r.json()

    async def case(self, case_id):
        r=await self.client.get(self.base+'/api/cases/'+quote(case_id,safe=''));r.raise_for_status();return r.json()

    async def evidence(self, record_key, content_hash):
        r=await self.client.get(self.base+'/api/evidence/'+quote(record_key,safe=''),params={'content_hash':content_hash})
        r.raise_for_status();return r.json()

    async def status(self):
        r=await self.client.get(self.base+'/api/experience-status');r.raise_for_status();return r.json()

    async def recall(self, payload):
        return await self._recall(payload,'/api/experience-recall')

    async def recall_broad(self, payload):
        return await self._recall(payload,'/api/experience-recall-broad')

    async def _recall(self, payload, endpoint):
        r=await self.client.post(self.base+endpoint,json=payload)
        r.raise_for_status();job_id=r.json()['job_id']
        try:
            while True:
                r=await self.client.get(self.base+'/api/jobs/'+quote(job_id,safe=''))
                r.raise_for_status();job=r.json()
                if job['status']=='completed':return {'job_id':job_id,**job['payload']}
                if job['status'] in ('failed','interrupted'):
                    raise ServiceError('MATCHER_RECALL_FAILED: '+job.get('message',''),
                        details={'matcher_job_id':job_id,'matcher_job_status':job['status']})
                await asyncio.sleep(.5)
        except asyncio.CancelledError:
            # The caller's recall budget cancels polling, never falls back
            # to a locally built index or to loading the query patient's summary.
            raise


class LocalTimelineClient:
    def __init__(self, index):
        self.index=index

    async def get(self, case_id):
        return self.index.timeline(case_id)


async def load_context(settings, client, patient_id):
    if not settings.context_api_url:
        raise ServiceError('CONTEXT_API_NOT_CONFIGURED')
    r=await client.get(settings.context_api_url.rstrip('/')+'/patients/'+quote(patient_id,safe='')+'/context',
                       headers={'Authorization':'Bearer '+settings.context_api_token} if settings.context_api_token else {})
    r.raise_for_status();return r.json()
