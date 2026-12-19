import asyncio
import json
import math
import time
from typing import Callable
import httpx
import numpy as np
from .models import digest
from .provider_audit import PrivateProviderAudit,AuditStorageError,current_provider_job
from uuid import uuid4


class ProviderError(RuntimeError): pass


def endpoint(base, path):
    return base.rstrip('/')+'/'+path.lstrip('/')


def parse_json(text):
    text=text.strip()
    if text.startswith('```'):
        lines=text.splitlines(); text='\n'.join(lines[1:-1])
    try: value=json.loads(text)
    except (ValueError,TypeError) as e: raise ProviderError('模型返回的 JSON 无法解析') from e
    if not isinstance(value,dict): raise ProviderError('模型输出必须是 JSON 对象')
    return value


def normalize_vector(value):
    try: v=np.asarray(value,dtype=np.float32)
    except (TypeError,ValueError) as e: raise ProviderError('向量格式异常') from e
    if v.ndim!=1 or not len(v) or not np.all(np.isfinite(v)): raise ProviderError('向量维度或数值异常')
    norm=float(np.linalg.norm(v))
    if not math.isfinite(norm) or norm<=0: raise ProviderError('返回零向量或无效向量')
    return (v/norm).tolist()


def score_values(data, count):
    if isinstance(data,dict):
        raw=next((data[k] for k in ('results','data','scores') if k in data),None)
    else: raw=data
    if not isinstance(raw,list) or len(raw)!=count: raise ProviderError('重排返回数量与候选数量不一致')
    out=[None]*count
    indexed=any(isinstance(x,dict) and 'index' in x for x in raw)
    for i,item in enumerate(raw):
        if isinstance(item,dict):
            if indexed and 'index' not in item: raise ProviderError('重排结果索引缺失')
            index=item.get('index',i)
            value=next((item[k] for k in ('relevance_score','score') if k in item),None)
        else: index=i;value=item
        if type(index) is not int or index<0 or index>=count or out[index] is not None: raise ProviderError('重排结果索引重复或越界')
        try: value=float(value)
        except (TypeError,ValueError) as e: raise ProviderError('重排分数格式异常') from e
        if not math.isfinite(value): raise ProviderError('重排分数不是有限数值')
        out[index]=value
    return out


class Providers:
    def __init__(self, settings, store, transport=None):
        self.s=settings;self.store=store;self.transport=transport
        self.semaphore=asyncio.Semaphore(settings.concurrency)
        self.llm_lock=asyncio.Lock();self.next_llm_call=0.0

    async def pace(self,path):
        if path!='chat/completions':return
        async with self.llm_lock:
            delay=self.next_llm_call-time.monotonic()
            if delay>0:await asyncio.sleep(delay)
            self.next_llm_call=time.monotonic()+self.s.llm_min_interval
    async def post(self,role,base,key,model,path,payload):
        if not base: raise ProviderError(f'{role} API 尚未配置')
        started=time.perf_counter(); response_model='';usage={};status='failed'
        call_group=uuid4().hex if self.s.provider_audit_dir else None
        try:
            async with self.semaphore:
                async with httpx.AsyncClient(timeout=self.s.timeout,trust_env=False,transport=self.transport) as client:
                    for attempt in range(3):
                        try:
                            await self.pace(path)
                            headers={'Authorization':'Bearer '+key} if key else {}
                            if self.s.provider_audit_dir:
                                request=client.build_request('POST',endpoint(base,path),headers=headers,json=payload)
                                audit=PrivateProviderAudit(self.s.provider_audit_dir,{
                                    'role':role,'configured_model':model,'configured_revision':self.s.model_revision,
                                    'configuration_fingerprint':self.s.fingerprint(),'logical_call_id':call_group,
                                    'attempt':attempt+1,'job_id':current_provider_job.get(),
                                    'run_id':self.s.provider_audit_run_id},request,
                                    secrets=(self.s.llm_key,self.s.embedding_key,self.s.reranker_key))
                                try:response=await client.send(request)
                                except BaseException as exc:
                                    try:audit.failed(exc)
                                    except AuditStorageError:
                                        if not isinstance(exc,asyncio.CancelledError):raise
                                    raise
                                audit.received(response)
                            else:
                                response=await client.post(endpoint(base,path),headers=headers,json=payload)
                            if response.status_code in (429,500,502,503,504) and attempt<2:
                                try:delay=float(response.headers.get('Retry-After',''))
                                except ValueError:delay=15*(attempt+1) if response.status_code==429 else 1+2**attempt
                                await asyncio.sleep(max(0,min(delay,60)));continue
                            if response.status_code>=400:
                                if response.status_code==420 and '校园网/VPN' in response.text:
                                    raise ProviderError(f'{role} 接口要求校园网/VPN访问（HTTP 420）；请连接后重试')
                                raise ProviderError(f'{role} 接口 HTTP {response.status_code}')
                            result=response.json()
                            if not isinstance(result,(dict,list)): raise ProviderError(f'{role} 接口响应格式异常')
                            if isinstance(result,dict): response_model=str(result.get('model',''));usage=result.get('usage') or {}
                            status='ok';return result
                        except AuditStorageError as e:raise ProviderError('模型调用审计保存失败') from e
                        except (httpx.TimeoutException,httpx.NetworkError) as e:
                            if attempt==2: raise ProviderError(f'{role} 接口超时或连接失败') from e
                            await asyncio.sleep(1+2**attempt)
                        except ValueError as e: raise ProviderError(f'{role} 接口返回非 JSON') from e
        finally:
            self.store.usage(role,model,response_model,round((time.perf_counter()-started)*1000),usage,status)

    async def chat(self,system,prompt,role='extract'):
        cache_key=digest([self.s.fingerprint(),role,system,prompt])
        cached=self.store.cached_model(cache_key) if role in {'normalize','verify'} else None
        if cached:return cached
        payload={'model':self.s.llm_model,'messages':[{'role':'system','content':system},{'role':'user','content':prompt}],
                 'temperature':0,'max_tokens':self.s.max_output_tokens,'chat_template_kwargs':{'enable_thinking':self.s.thinking}}
        if self.s.json_mode: payload['response_format']={'type':'json_object'}
        result=await self.post(role,self.s.llm_base,self.s.llm_key,self.s.llm_model,'chat/completions',payload)
        try:
            choice=result['choices'][0]
            if choice.get('finish_reason')=='length': raise ProviderError('模型输出被截断')
            content=choice['message']['content']
            if not isinstance(content,str) or not content.strip(): raise ProviderError('模型返回空内容')
        except (KeyError,IndexError,TypeError) as e: raise ProviderError('模型对话响应结构异常') from e
        value=parse_json(content);model=str(result.get('model') or self.s.llm_model)
        if role in {'normalize','verify'}:self.store.cache_model(cache_key,value,model)
        return value,model

    async def embed(self,texts,query=False):
        encoded=[]
        for t in texts:
            if query and self.s.query_instruction:
                t='Instruct: Retrieve clinical cases with matching anatomical symptom relations and disease progression.\nQuery: '+t
            encoded.append(t)
        keys=[digest([self.s.embedding_base,self.s.embedding_model,self.s.model_revision,'query' if query else 'document',text]) for text in encoded]
        cached=[self.store.cached_model(key) if query else None for key in keys]
        output=[item[0] if item else None for item in cached]
        missing=[index for index,value in enumerate(output) if value is None]
        for start in range(0,len(missing),16):
            indices=missing[start:start+16];batch=[encoded[index] for index in indices]
            result=await self.post('embedding',self.s.embedding_base,self.s.embedding_key,self.s.embedding_model,'embeddings',{'model':self.s.embedding_model,'input':batch})
            data=result.get('data') if isinstance(result,dict) else None
            if not isinstance(data,list) or len(data)!=len(batch): raise ProviderError('嵌入响应数量不一致')
            seen=set()
            for entry in data:
                idx=entry.get('index')
                if type(idx) is not int or idx<0 or idx>=len(batch) or idx in seen: raise ProviderError('嵌入响应索引异常')
                seen.add(idx);v=normalize_vector(entry.get('embedding'))
                output[indices[idx]]=v
                if query:self.store.cache_model(keys[indices[idx]],v,str(result.get('model') or self.s.embedding_model))
        dimensions={len(v) for v in output}
        if len(dimensions)>1: raise ProviderError('同一服务返回的向量维度不一致，需要重建索引')
        return output

    async def rerank(self,query,documents):
        if not documents:return []
        cache_key=digest([self.s.fingerprint(),'rerank',query,documents])
        cached=self.store.cached_model(cache_key)
        if cached:return cached[0]
        result=await self.post('reranker',self.s.reranker_base,self.s.reranker_key,self.s.reranker_model,self.s.reranker_endpoint,
            {'model':self.s.reranker_model,'query':query,'documents':documents,'top_n':len(documents),'return_documents':False})
        scores=score_values(result,len(documents))
        if self.s.reranker_scale not in ('raw','sigmoid'): raise ProviderError('必须明确重排分数标度')
        if self.s.reranker_scale=='sigmoid' and any(v<0 or v>1 for v in scores): raise ProviderError('重排分数超出配置的 0—1 标度')
        # Ordering does not need normalization. Retain raw service scores unchanged.
        self.store.cache_model(cache_key,scores,self.s.reranker_model)
        return scores

    async def probe(self):
        async def one(role,call):
            try: value=await call();return {'role':role,'ok':True,'detail':value}
            except Exception as e:return {'role':role,'ok':False,'detail':str(e) if isinstance(e,ProviderError) else type(e).__name__}
        async def llm():
            value,model=await self.chat('Return JSON only.','Return {"ok":true}.','probe');return {'model':model,'valid_json':value.get('ok') is True}
        async def emb():
            v=await self.embed(['这是接口连通测试。']);return {'dimension':len(v[0])}
        async def rank():
            scores=await self.rerank('苹果是一种水果',['苹果属于水果。','火车在轨道上行驶。']);return {'scores':scores,'relevance_order':scores[0]>scores[1]}
        return await asyncio.gather(one('DeepSeek',llm),one('Qwen3',emb),one('BGE',rank))
