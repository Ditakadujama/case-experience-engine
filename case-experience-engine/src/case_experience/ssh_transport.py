"""Direct SSH command transport. No forwarding, proxies, or credential logging."""
import asyncio
import base64
import json
import os
import termios
from datetime import datetime
import pexpect
from .adapters import ServiceError
from .record_parser import parse_rows
from .models import BuildRequest,Context,ContextSource
from .temporal import snapshot_hash


class SSHGateway:
    def __init__(self,settings):
        self.s=settings;self.child=None;self.lock=asyncio.Lock()

    async def connect(self):
        if self.child and self.child.isalive():return
        env={k:v for k,v in os.environ.items() if k.lower() not in ('http_proxy','https_proxy','all_proxy')}
        args=['-T','-F','/dev/null','-o','ProxyCommand=none','-o','ProxyJump=none',
              '-o','StrictHostKeyChecking=accept-new','-o','ConnectTimeout=15','-o','ServerAliveInterval=30',
              '-p',str(self.s.ssh_port),self.s.ssh_user+'@'+self.s.ssh_host,self.s.ssh_gateway_command]
        self.child=pexpect.spawn('/usr/bin/ssh',args,env=env,encoding='utf-8',echo=False,timeout=self.s.http_timeout_seconds,maxread=65536)
        attrs=termios.tcgetattr(self.child.child_fd);attrs[3]&=~(termios.ICANON|termios.ECHO)
        termios.tcsetattr(self.child.child_fd,termios.TCSANOW,attrs)
        result=await self.child.expect(['CE_RPC_READY',r'(?i)password:',pexpect.EOF],async_=True)
        if result==1:
            self.child.sendline(self.s.ssh_password)
            result=await self.child.expect(['CE_RPC_READY',r'(?i)password:',pexpect.EOF],async_=True)
        if result!=0:
            self.close();raise ServiceError('SSH_GATEWAY_AUTH_OR_STARTUP_FAILED')

    async def call(self,op,params=None):
        async with self.lock:
            try:
                await self.connect()
                line=base64.b64encode(json.dumps({'op':op,'params':params or {}},ensure_ascii=False).encode()).decode()
                self.child.sendline(line)
                await self.child.expect(r'CE_RPC_RESULT ([A-Za-z0-9+/=]+)\r?\n',async_=True)
                response=json.loads(base64.b64decode(self.child.match.group(1)))
                if not response['ok']:raise ServiceError('SSH_GATEWAY_'+response.get('error_type','FAILED'))
                return response['data']
            except BaseException:
                self.close();raise

    def close(self):
        if self.child:self.child.close(force=True)
        self.child=None

    async def catalog(self,limit=30):return await self.call('catalog',{'limit':limit})

    async def get(self,case_id):
        rows=await self.call('raw',{'patient_id':case_id})
        if not rows:raise ValueError('PATIENT_NOT_FOUND_IN_CURRENT_SOURCE')
        timeline,limitations=parse_rows(case_id,rows)
        return timeline

    async def context(self,patient_id,question='待输入医生问题',anchor_time=None):
        timeline=await self.get(patient_id)
        anchor=datetime.fromisoformat(anchor_time) if anchor_time else max(e.available_at for e in timeline.events)
        if anchor.tzinfo is None:raise ValueError('ANCHOR_REQUIRES_TIMEZONE')
        known=[e for e in timeline.events if e.available_at<=anchor and e.occurred_at<=anchor]
        if not known:raise ValueError('NO_PROGRESS_DOCUMENT_AT_ANCHOR')
        latest_day=max(e.available_at for e in known).date()
        snippets=[e.text for e in known if e.available_at.date()==latest_day and e.kind=='observation']
        text='\n'.join(snippets)[-5500:]
        return BuildRequest(query_patient_id=patient_id,query_anchor_time=anchor,doctor_question=question,
            current_patient_key_context=Context(patient_summary=text,
                source_metadata={key:ContextSource(source_id='original-context-'+key,
                    available_time=max(e.available_at for e in known),version=snapshot_hash(known),
                    time_basis='document_timestamp') for key in ('patient_summary','current_structured_state')},
                current_key_issues=['上下文取比较时点前最近一日原始病程记录；请核对该时点及记录是否足以代表当前病情，未提供的事实不能视为正常']),fixed_knowledge=[]).model_dump(mode='json')
