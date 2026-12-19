"""Recheck the rejected clock review using identifiers bound to literal spans."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import sys

root=Path(__file__).resolve().parent
parent=Path('/data/.ce-remediation-20261111/original-labeled-clock-review-v1/A002.private.json')
os.umask(0o077)
sys.path.insert(0,'/data/clinical-trajectory-matcher/src')
from clinical_matcher.config import Settings
from clinical_matcher.providers import Providers
from clinical_matcher.store import Store

settings=Settings.load(Path('/data/clinical-trajectory-matcher'))
provider=Providers(settings,Store(settings))
PROMPT='''判断指定时间标签是否明确属于原文中已经实施的行动。时间标签本身不足以证明行动已发生。
只使用编号指向原文，区分计划、文书时间和实际发生。实际发生必须引用独立于时间标签的实施证据。
输出JSON对象 {"verdict":"EXECUTED_AT_LABELED_TIME/PLANNED/DOCUMENT_CLOCK/UNVERIFIED","clock_ref":"L001","execution_refs":["S001"]}。
没有实施证据时execution_refs为空。不要猜测原因、疗效或观察时点。'''

async def main():
    source=json.loads(parent.read_text())
    assert source['result']['status']=='MODEL_REFERENCE_REJECTED'
    document=source['request']['document']
    label=source['request']['specified_clock']
    assert label in document
    spans={};segments=[]
    for match in re.finditer(r'[^。；\n]+[。；]?',document):
        for start in range(match.start(),match.end(),260):
            end=min(start+260,match.end())
            identifier=f'S{len(segments)+1:03d}'
            spans[identifier]=(start,end)
            segments.append({'id':identifier,'text':document[start:end]})
    payload={'clock_label':{'id':'L001','text':label},'original_spans':segments}
    private={'parent_sha256':hashlib.sha256(parent.read_bytes()).hexdigest(),'request':payload}
    status='REVIEW_FAILED'
    details={}
    try:
        encoded=json.dumps(payload,ensure_ascii=False)
        if len(encoded)>24000:
            status='ORIGINAL_DOCUMENT_OVER_BUDGET'
        else:
            async with asyncio.timeout(75):
                reviewed,model=await provider.chat(PROMPT,encoded,'verify')
            private.update(raw_model_output=reviewed,model=model)
            verdict=reviewed.get('verdict'); refs=reviewed.get('execution_refs')
            valid=(reviewed.get('clock_ref')=='L001' and
                verdict in {'EXECUTED_AT_LABELED_TIME','PLANNED','DOCUMENT_CLOCK','UNVERIFIED'}
                and isinstance(refs,list) and all(isinstance(ref,str) and ref in spans for ref in refs))
            if valid:
                valid=bool(refs)==(verdict=='EXECUTED_AT_LABELED_TIME')
                if refs and not any(len(document[spans[ref][0]:spans[ref][1]].replace(label,'').strip())>=4 for ref in refs):
                    valid=False
            status=verdict if valid else 'MODEL_REFERENCE_REJECTED'
            if valid:
                private['execution_offsets_in_frozen_document']=[spans[ref] for ref in refs]
                details['source_refs_valid']=True
    except Exception as exc:
        details['error_type']=type(exc).__name__
    report={'status':'FINISHED','review_status':status,'sample':2,'first_review_preserved':True,**details,
            'scope':'automatic source review of action timing; no measured response window inferred'}
    with (root/'review.private.json').open('x') as stream:json.dump({**private,'result':report},stream,indent=2,ensure_ascii=False)
    with (root/'summary.json').open('x') as stream:json.dump(report,stream,indent=2)
    print(json.dumps(report),flush=True)

asyncio.run(main())
