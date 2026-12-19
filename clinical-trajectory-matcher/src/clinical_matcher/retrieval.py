from collections import Counter, defaultdict
import asyncio
import math
import re
import numpy as np
from .trajectory import CLINICAL_KINDS
from .vectors import QdrantIndex


def tokenize(text):
    words=re.findall(r'[a-z0-9]+|[\u4e00-\u9fff]+',text.lower())
    tokens=[]
    for word in words:
        if re.fullmatch(r'[\u4e00-\u9fff]+',word):
            tokens.extend(word[i:i+2] for i in range(max(len(word)-1,1)))
        else:tokens.append(word)
    return tokens


def documents(facts,extra_concepts=None,extra_kinds=None):
    """A separate semantic record for each clinical problem/observation, never a whole-case truncation.

    ``extra_concepts`` are planned comparison conditions: their facts are indexed and
    searchable even when the kind (treatment, lab, observation) is not a clinical problem.
    ``extra_kinds`` widens the indexed fact kinds for a deliberate rebuild of the affected
    types (treatment, lab, observation) so a requested state can also be found by vector.
    """
    extra=set(extra_concepts or ());kinds=set(extra_kinds or ())
    seen=set();docs=[]
    for f in facts:
        if f.role!='current' or (f.kind not in CLINICAL_KINDS and f.kind not in kinds
                                 and not f.critical and f.concept not in extra):continue
        for text in evidence_chunks(f):
            if text in seen:continue
            seen.add(text);docs.append({'text':text,'concept':f.concept,'fact_id':f.id})
    return docs


def evidence_chunks(fact,limit=2200):
    text=fact.text()
    if len(text)<=limit:return [text]
    # Repeat the bound relation in each evidence segment; full quotes remain stored for verification.
    prefix=text[:-len(fact.evidence.quote)]
    room=max(100,limit-len(prefix));quote=fact.evidence.quote
    return [prefix+quote[i:i+room] for i in range(0,len(quote),room)]


class HybridRetriever:
    def __init__(self,providers,settings,per_channel=30):
        self.p=providers;self.s=settings;self.limit=per_channel;self.index=None
        self.last_audit=None
    async def retrieve(self,query_facts,cases,focus,vector_only=False,lexical_only=False,extra_concepts=None):
        self.last_audit={'status':'EMPTY','channels':{},'fusion':[],
                         'per_channel_limit':self.limit,'rrf_k':60,'vector_query_filters':[]}
        query_docs=documents([f for f in query_facts if f.concept in focus],extra_concepts)
        if not query_docs:return []
        all_docs=[]
        for cid,item in cases.items():
            for doc in documents(item['facts'],extra_concepts):all_docs.append({**doc,'case_id':cid})
        if not all_docs:return []
        indices=defaultdict(list)
        for i,doc in enumerate(all_docs): indices[doc['case_id']].append(i)
        vector=defaultdict(list)
        if not lexical_only:
            qvectors=await self.p.embed([d['text'] for d in query_docs],query=True)
            if self.index is None:self.index=QdrantIndex(self.s)
            candidate_ids=set(cases)
            active_fact_ids={doc['fact_id'] for doc in all_docs}
            for vector_query in qvectors:
                best={}
                filter_audit={}
                points=await asyncio.to_thread(self.index.search,vector_query,self.s.fingerprint(),
                    max(self.limit*8,100),active_fact_ids=active_fact_ids,audit=filter_audit)
                self.last_audit['vector_query_filters'].append(filter_audit)
                for point in points:
                    payload=point.payload or {};cid=payload.get('case_id')
                    if cid in candidate_ids: best[cid]=max(best.get(cid,float('-inf')),float(point.score))
                for cid,score in best.items():vector[cid].append(score)
        vector={cid:float(np.mean(scores)) for cid,scores in vector.items() if scores}
        channels={'vector':vector}
        if not vector_only:
            lexical,concepts=self.lexical_scores(all_docs,query_docs,indices,focus)
            channels={'keyword':lexical,'concept':concepts} if lexical_only else {**channels,'keyword':lexical,'concept':concepts}
        selected={};channel_audit={}
        for name,scores in channels.items():
            channel_audit[name]=[]
            ranking=sorted(scores,key=lambda cid:(-scores[cid],cid))[:self.limit]
            for rank,cid in enumerate(ranking,1):
                if name!='vector' and scores[cid]<=0:continue
                channel_audit[name].append({'case_id':cid,'rank':rank,'raw_score':float(scores[cid])})
                selected.setdefault(cid,{'case_id':cid,'fusion_score':0.0,'channels':{},'vector_score':vector.get(cid,0.0)})
                selected[cid]['channels'][name]={'rank':rank,'score':round(scores[cid],6)}
                selected[cid]['fusion_score']+=1/(60+rank)
        result=sorted(selected.values(),key=lambda x:(-x['fusion_score'],x['case_id']))
        self.last_audit.update(status='COMPLETED',channels=channel_audit,
            fusion=[{'case_id':item['case_id'],'rank':rank,'score':item['fusion_score']}
                    for rank,item in enumerate(result,1)])
        return result

    @staticmethod
    def lexical_scores(all_docs,query_docs,indices,focus):
        tokens=[Counter(tokenize(x['text'])) for x in all_docs]
        df=Counter(t for doc in tokens for t in doc)
        avg=sum(sum(doc.values()) for doc in tokens)/len(tokens)
        qtokens=sorted({t for doc in query_docs for t in tokenize(doc['text'])})
        bm=[]
        for doc in tokens:
            length=sum(doc.values());score=0.0
            for t in qtokens:
                tf=doc.get(t,0)
                if not tf:continue
                idf=math.log(1+(len(tokens)-df[t]+.5)/(df[t]+.5))
                score+=idf*(tf*2.2)/(tf+1.2*(.25+.75*length/max(avg,1)))
            bm.append(score)
        lexical={cid:max(bm[i] for i in ix) for cid,ix in indices.items()}
        concepts={cid:len(set(focus)&{all_docs[i]['concept'] for i in ix})/max(len(focus),1) for cid,ix in indices.items()}
        return lexical,concepts
