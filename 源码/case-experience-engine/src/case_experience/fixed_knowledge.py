"""Real evidence-service adapter with explicit provenance gaps and fallback."""
import hashlib
import json
from time import monotonic

import httpx


class FixedKnowledgeClient:
    def __init__(self,settings,client):
        self.s=settings;self.client=client

    async def retrieve(self,question,trace,max_chars):
        request={'question':question}
        trace.save('13_fixed_rag_query',request)
        started=monotonic()
        result={'status':'UNAVAILABLE','knowledge':[],'sources':[],'omissions':[],
                'limitations':[],'five_layer_trace_complete':False}
        try:
            response=await self.client.post(self.s.fixed_knowledge_url.rstrip('/')+'/api/evidence',
                json=request,timeout=self.s.fixed_knowledge_timeout_seconds)
            result['http_status']=response.status_code
            response.raise_for_status();body=response.json()
            trace.save('13_fixed_hits',body)
            if not isinstance(body,dict) or not isinstance(body.get('evidence'),list):
                raise ValueError('invalid_evidence_shape')
            evidence=body['evidence']
            if type(body.get('count')) is not int or body['count']!=len(evidence):
                raise ValueError('evidence_count_mismatch')
            used=0
            for index,item in enumerate(evidence):
                if not isinstance(item,dict) or not isinstance(item.get('content'),str) or not isinstance(item.get('source_title',''),str):
                    raise ValueError('invalid_evidence_item')
                content=item['content'];title=item.get('source_title','')
                if not content.strip():
                    result['omissions'].append({'index':index,'reason':'empty_evidence'});continue
                identifier=f'FIXED_{index+1}'
                text=f'[{identifier}] 出处：{title or "来源标题缺失"}\n{content}'
                cost=len(json.dumps(text,ensure_ascii=False))+2
                if used+cost>max_chars or len(result['knowledge'])>=30:
                    result['omissions'].append({'index':index,'reason':'input_budget'});continue
                result['knowledge'].append(text);used+=cost
                # Hash identifies the returned bytes, not an upstream source revision.
                result['sources'].append({'evidence_id':identifier,'source_title':title,
                    'content_sha256':hashlib.sha256(content.encode()).hexdigest(),
                    'source_version':item.get('source_version'),
                    'layer_nodes':item.get('layer_nodes'),'retrieval_path':item.get('retrieval_path'),
                    'applicability':item.get('applicability')})
            result['status']='AVAILABLE' if result['knowledge'] else 'EMPTY' if not evidence else 'NO_USABLE_EVIDENCE'
            result['limitations'].append('来源版本、层级节点、路径、适用条件必须来自知识服务；内容哈希不能替代文献版本。')
            if any(not s['source_version'] or not s['layer_nodes'] or not s['retrieval_path'] for s in result['sources']):
                result['limitations'].append('当前检索返回未提供完整五层溯源，不得声称五层核验通过。')
            if result['omissions']:result['limitations'].append('部分知识片段因空内容或输入预算未纳入；完整返回见运行记录。')
        except (httpx.HTTPError,ValueError,TypeError) as exc:
            result.update(status='UNAVAILABLE',knowledge=[],sources=[],error_type=type(exc).__name__)
            result['limitations']=['固定知识检索失败，本次未使用检索增强；不能声称回答得到固定知识支持。']
        result['elapsed_ms']=round((monotonic()-started)*1000,3)
        trace.save('13_fixed_case_mix',result)
        return result
