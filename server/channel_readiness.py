"""Admission for a NEW send, independent of historical result lookup."""
from __future__ import annotations
import threading
import time

class ChannelUnavailable(ValueError):
    submitted=False
    def __init__(self, code, hint):
        self.code=code;self.hint=hint
        super().__init__(hint)

class ChannelAdmission:
    GATEWAY_CACHE_SECONDS=1.5
    def __init__(self, service, institution, transport, enabled, runtime, *, clock=time.monotonic):
        self.service,self.institution,self.transport=service,institution,transport
        self.enabled,self.runtime=enabled,runtime
        self.clock=clock;self._gateway={};self._gateway_lock=threading.Lock()
    def report(self, owner):
        if not self.enabled:return {'ready':False,'code':'DISPATCH_DISABLED','hint':'通道不可用：发送后台未启动，本次未提交'}
        workers=self.runtime.get('workers',{})
        if not all(workers.get(name,{}).get('running') for name in ('dispatch','inbox')):
            return {'ready':False,'code':'DISPATCH_NOT_RUNNING','hint':'通道不可用：收发后台未运行，本次未提交'}
        errors=self.runtime.get('background_errors',{})
        if any(name in errors for name in ('dispatch','inbox')):
            return {'ready':False,'code':'CHANNEL_WORKER_FAILED','hint':'通道不可用：收发后台异常，本次未提交'}
        binding=self.service.repo.binding_for(owner)
        if not binding:return {'ready':False,'code':'ACCOUNT_NOT_SELECTED','hint':'通道不可用：尚未选择企点号，本次未提交'}
        if binding.get('transport','oss')!='oss':
            return {'ready':False,'code':'TRANSPORT_RETIRED','hint':'通道不可用：邮件通道已停用，请切换到文件中转；本次未提交'}
        if self.institution is not None:
            inst=self.institution
            if not inst.configured or getattr(inst,'changing',False):
                return {'ready':False,'code':'CONNECTION_NOT_READY','hint':'通道不可用：连接配置尚未加载，本次未提交'}
            adapter=inst.current_adapter(owner)
            if adapter is None:return {'ready':False,'code':'BINDING_NOT_READY','hint':'通道不可用：请保存当前工作台与企点号选择，本次未提交'}
            channel=inst.availability(binding['workbench_id'],binding['account_uid'],
                                      **({'owner':owner} if hasattr(inst,'claims') else {}))
            if not channel['ready']:
                return {**channel,'hint':'通道不可用：'+channel['hint']+'；本次未提交'}
            claim=getattr(adapter,'claim_record',{})
            if hasattr(adapter,'managed_claim') and not inst.claims.permits_adapter(adapter):
                if claim.get('state') in ('conflict','released','occupied'):
                    return {'ready':False,'code':'ACCOUNT_CLAIM_CONFLICT','hint':'企点号的占用尚未确认，请在账号设置查看采集端裁决'}
                return {'ready':False,'code':'ACCOUNT_CLAIM_PENDING','hint':'采集端尚未确认当前用户占用此企点号，请在账号设置保存原号以续接'}
            if not adapter.context_ready:
                renewal = '，仍需采集端确认本次中转凭据' if getattr(adapter, 'transport_renewal_pending', False) else ''
                return {'ready':False,'code':'CONTEXT_NOT_READY','hint':f'通道不可用：已选企点号在线，当前发送会话尚未确认{renewal}，本次未提交'}
        elif self.transport is None:
            return {'ready':False,'code':'TRANSPORT_NOT_CONFIGURED','hint':'通道不可用：尚未配置收发通道，本次未提交'}
        return {'ready':True,'code':'READY','hint':'收发后台已运行'}
    def __call__(self, owner):
        state=self.report(owner)
        if not state['ready']:raise ChannelUnavailable(state['code'],state['hint'])
        if self.institution is not None and not self._gateway_ready(owner,self.institution.current_adapter(owner)):
            raise ChannelUnavailable('GATEWAY_UNAVAILABLE','通道不可用：文件网关连接失败，本次未提交')
    def _gateway_ready(self, owner, adapter):
        """One gateway probe per owner/adapter per short window; background loops share it."""
        now=self.clock()
        with self._gateway_lock:
            cached=self._gateway.get(owner)
            if cached and cached[0] is adapter and now<cached[1]:return cached[2]
        try:
            adapter.outbound.pending();ready=True
        except Exception:ready=False
        with self._gateway_lock:
            self._gateway[owner]=(adapter,now+self.GATEWAY_CACHE_SECONDS,ready)
        return ready
