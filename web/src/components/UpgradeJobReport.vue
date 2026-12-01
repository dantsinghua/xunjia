<script setup lang="ts">
import { computed } from 'vue'
import type { UpgradeDiagnostics, UpgradeJobState, UpgradeSyncStatus } from '../api'
import { shanghaiStamp } from '../lib/format'

const props = withDefaults(defineProps<{
  state: UpgradeSyncStatus
  unknown: boolean
  diagnostics: UpgradeDiagnostics | null
  /** 非操作员不展示诊断入口与相关引导 */
  diagnosticsVisible?: boolean
  diagnosticsOpen: boolean
  diagnosticsLoading: boolean
  diagnosticsError: string
  logError: string
}>(), { diagnosticsVisible: true })

// 阶段、恢复提示和时间线只依赖服务端快照；读取、恢复及提交锁由设置页维护。
const labels: Record<UpgradeJobState, string> = {
  queued: '等待执行', downloading: '正在同步升级包', verifying: '正在校验升级包',
  installing: '正在安装', succeeded: '升级成功', failed: '升级失败',
  unknown: '结果待核对', empty: '暂无升级包',
}
const phaseLabels: Record<string, string> = {
  ...labels, preflight: '正在检查安装条件', preparing: '正在准备新版本',
  prepared: '新版本准备完成', switching: '正在切换版本', restarting: '正在重启服务',
  checking: '正在检查服务状态', health: '正在检查服务健康状态', health_check: '正在检查服务健康状态',
  rollback: '正在恢复旧版', rolling_back: '正在恢复旧版', rollback_check: '正在检查旧版服务状态',
  recovery: '正在核对中断任务', reconciling: '正在核对中断任务',
}
function phaseLabel(phase: string) { return phaseLabels[phase] || '状态待核对' }
const detail = computed(() => props.state.job?.detail)
const support = computed(() => props.diagnosticsVisible ? '请下载诊断日志并联系技术支持' : '请联系升级操作员处理')
const recovery = computed(() => {
  const job = props.state.job
  const phase = job?.recovery
  if (phase?.code === 'UPGRADE_RECOVERY_REQUESTED')
    return { stage: '恢复请求已受理，等待后台执行', message: '恢复请求已受理，等待后台执行。本页会自动读取结果，请勿重复提交。' }
  if (phase?.state === 'running')
    return { stage: '后台正在恢复旧版', message: '后台正在恢复旧版，本页会自动读取恢复结果。' }

  const rollback = detail.value?.rollback
  if (rollback === 'running') return { stage: '升级失败，正在恢复旧版', message: '正在自动恢复升级前版本，请等待恢复结果。' }
  if (rollback === 'failed') return { stage: '升级失败，自动恢复失败', message: `自动恢复未通过检查，${support.value}。` }
  if (rollback === 'restored') {
    let message = '已回退到升级前版本，服务健康状态尚待确认。' + (props.diagnosticsVisible ? '请查看诊断记录。' : '请联系升级操作员核对。')
    if (detail.value?.health === 'failed') message = `已回退到升级前版本，但旧版服务健康检查未通过，${support.value}。`
    if (detail.value?.health === 'ready') message = props.diagnosticsVisible ? '已回退到升级前版本，旧版服务健康检查通过。可继续使用旧版，并下载诊断日志交给技术支持。' : '已回退到升级前版本，旧版服务健康检查通过，可继续使用旧版。'
    return { stage: '升级失败，已回退旧版', message }
  }
  const stage = job ? labels[job.state] || '状态待确认' : '尚无升级任务'
  return { stage, message: rollback === 'unknown' ? `旧版恢复结果尚未确认，${props.diagnosticsVisible ? '请查看诊断记录，' : ''}等待结果核对。` : '' }
})
function when(value?: number) { return shanghaiStamp(value, '尚无记录') }
</script>

<template>
  <dl class="summary">
    <div><dt>当前版本</dt><dd class="build">{{ state.current_build || '暂未取得版本' }}</dd></div>
    <div><dt>最近任务</dt><dd>{{ recovery.stage }}</dd></div>
    <div v-if="detail?.phase"><dt>当前阶段</dt><dd>{{ phaseLabel(detail.phase) }}</dd></div>
    <div v-if="detail?.previous_build"><dt>升级前版本</dt><dd class="build">{{ detail.previous_build }}</dd></div>
    <div v-if="state.job?.target_build"><dt>目标版本</dt><dd class="build">{{ state.job.target_build }}</dd></div>
    <div v-if="state.job"><dt>更新时间</dt><dd>{{ when(state.job.updated_at) }}</dd></div>
  </dl>
  <p v-if="state.job?.message" role="status" :class="{ error: state.job.state === 'failed', warning: state.job.state === 'unknown' }">{{ state.job.message }}</p>
  <p v-if="recovery.message" role="status" :class="{ error: detail?.rollback === 'failed', warning: detail?.rollback !== 'restored' }" data-testid="upgrade-recovery">{{ recovery.message }}</p>
  <p v-if="detail?.code" class="diagnostic-code">错误码：{{ detail.code }}</p>
  <p v-if="state.hint">{{ state.hint }}</p>
  <p v-if="!state.enabled" class="warning">升级通道尚未启用，请联系运维完成配置。</p>
  <p v-else-if="!state.can_upgrade">当前暂不能执行升级，请查看后台返回的状态提示。</p>
  <p v-if="unknown" class="warning" role="status">升级结果尚未确认，已暂停再次同步。{{ diagnosticsVisible ? '可查看诊断或下载日志交给技术支持' : '请联系升级操作员核对' }}，系统不会重复下载或安装。</p>
  <p v-if="state.job?.state === 'succeeded'">升级已完成，可刷新页面加载新版本。</p>
  <div v-if="state.job && diagnosticsVisible" class="diagnostics" data-testid="upgrade-diagnostics">
    <p v-if="logError" role="alert" class="error">{{ logError }}</p>
    <div v-if="diagnosticsOpen" id="upgrade-timeline" :aria-busy="diagnosticsLoading">
      <p>这里展示已脱敏的升级阶段和结果，可直接下载日志交给技术支持。</p>
      <p v-if="diagnosticsError" role="alert" class="error">{{ diagnosticsError }}</p>
      <p v-if="diagnosticsLoading" role="status">正在读取诊断…</p>
      <p v-if="diagnostics?.job.code" class="diagnostic-code">任务错误码：{{ diagnostics.job.code }}</p>
      <ol v-if="diagnostics?.events.length" class="timeline">
        <li v-for="item in diagnostics.events" :key="item.id">
          <div><time>{{ when(item.at) }}</time> · {{ phaseLabel(item.phase) }}</div>
          <p>{{ item.message }}</p>
          <span v-if="item.code" class="diagnostic-code">{{ item.code }}</span>
        </li>
      </ol>
      <p v-else-if="diagnostics && !diagnosticsLoading">此任务暂无阶段记录，可下载已有诊断摘要。</p>
    </div>
  </div>
  <div class="retention">
    <p>下载文件保留 {{ state.retention?.days ?? state.retention_days }} 天。业务记录的保存期限独立管理。</p>
    <p v-if="state.retention?.last_run">最近清理：{{ when(state.retention.last_run) }}<span v-if="state.retention.removed != null"> · 清理 {{ state.retention.removed }} 项</span><span v-if="state.retention.blocked"> · 保留 {{ state.retention.blocked }} 项受保护或待核对内容</span></p>
    <p v-if="state.retention?.hint">{{ state.retention.hint }}</p>
  </div>
</template>

<style scoped>
p{color:#70665e;line-height:1.7;overflow-wrap:anywhere}.summary{display:grid;gap:12px;padding:12px;background:#faf8f5;border-radius:8px}.summary div{display:grid;grid-template-columns:6em minmax(0,1fr);gap:10px}dt{color:#70665e}dd{margin:0;overflow-wrap:anywhere}.build{font-family:var(--font-code);font-size:13px}
.error{color:#a02e2e}.warning{color:#885600}.retention{font-size:13px}
.diagnostics{border-top:1px solid #e8e2dc;margin-top:16px}.timeline{padding-left:22px;max-height:360px;overflow:auto}.timeline li{padding:8px 0;overflow-wrap:anywhere}.timeline p{margin:4px 0}.timeline time{color:#70665e;font-size:13px}.diagnostic-code{font-family:var(--font-code);font-size:12px;overflow-wrap:anywhere}
@media(max-width:480px){.summary div{grid-template-columns:minmax(0,1fr);gap:4px}}
</style>
