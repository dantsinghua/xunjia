<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, type CollectorAccount, type CollectorCatalog, type CollectorContacts, type CollectorSelection } from '../api'
import { applyCollectorSelection, clearImAccount, buildOrgTree, imBoundAccount, imTarget, orgReadNotice, selectImTarget } from '../lib/imLink'
import OrgTree from './OrgTree.vue'
import { shanghaiStamp } from '../lib/format'

const props = withDefaults(defineProps<{ autoLoad?: boolean }>(), { autoLoad: true })
const emit = defineEmits<{ saved: []; availability: [boolean]; institution: [boolean] }>()
const initial = imBoundAccount.value
const saved = ref<CollectorSelection | null>(initial ? {
  workbench_id: initial.workbench_id, account_uid: initial.account_uid, version: initial.version || 0,
} : null)
const catalog = ref<CollectorCatalog | null>(null)
const workbenchId = ref(''), accountUid = ref(''), savedNickname = ref(initial?.account_nick || '')
const loading = ref(false), busy = ref(false), error = ref(''), notice = ref('')
const preview = ref<CollectorContacts | null>(null)
let catalogRequest = 0, actionRequest = 0, disposed = false, catalogInFlight = false
let timer: ReturnType<typeof setInterval> | undefined
const institutional = ref(false), now = ref(Date.now() / 1000), syncPending = ref(false)
let syncDeadline = 0, syncBaseline = { friends: 0, org: 0 }, syncReading = false
function expired(value?: number | null) { return institutional.value && (value == null || now.value - value >= 60 || value > now.value + 60) }
const workbench = computed(() => catalog.value?.workbenches.find(w => w.workbench_id === workbenchId.value))
function foreignClaim(item: CollectorAccount) {
  return item.occupancy === 'other' && !!(item.claim || item.claim_state)
}
const visibleAccounts = computed(() => workbench.value?.accounts.filter(item => !foreignClaim(item)
  && (!catalog.value?.directory_pending || samePair(saved.value, {workbench_id:workbenchId.value,account_uid:item.account_uid}))) || [])
const account = computed(() => visibleAccounts.value.find(a => a.account_uid === accountUid.value))
const sameSelection = computed(() => samePair(saved.value, {workbench_id:workbenchId.value, account_uid:accountUid.value}))
function claimState(item: CollectorAccount) {
  if (item.claim_state === 'conflict') return 'conflict'
  const selected = saved.value
  if (selected && selected.workbench_id === workbenchId.value && selected.account_uid === item.account_uid) {
    return selected.claim_state ?? item.claim_state
  }
  return item.claim_state
}
function cannotSelect(item: CollectorAccount) {
  return item.select_blocked === 'claim_upgrade_required' || item.occupancy === 'other' || claimState(item) === 'conflict'
}
const draftBlocked = computed(() => !!account.value && cannotSelect(account.value))
function occupancyLabel(item: CollectorAccount) {
  if (item.select_blocked === 'claim_upgrade_required') return '采集端升级后可选'
  const claim = claimState(item)
  if (claim === 'claim_pending') return '采集授权确认中'
  if (claim === 'conflict') return '采集授权冲突'
  if (claim === 'claimed') return item.occupancy === 'self' ? '本人使用中 · 采集授权已确认' : '采集授权已确认'
  if (item.occupancy === 'self') return '本人使用中'
  if (item.occupancy === 'other') return item.occupied_by ? `已被 ${item.occupied_by} 占用` : '已被其他用户占用'
  return item.occupancy === 'free' ? '未占用' : ''
}
const directorySaved = computed(() => {
  const wb = catalog.value?.workbenches.find(w => w.workbench_id === saved.value?.workbench_id)
  return { wb, account: wb?.accounts.find(a => a.account_uid === saved.value?.account_uid) }
})
const savedAvailable = computed(() => !!directorySaved.value.account && !foreignClaim(directorySaved.value.account))
const savedStale = computed(() => !!directorySaved.value.wb?.stale || !!directorySaved.value.account?.stale || directorySaved.value.account?.available === false || expired(directorySaved.value.account?.updated_at || directorySaved.value.wb?.updated_at))
const savedNeedsUpgrade = computed(() => directorySaved.value.account?.select_blocked === 'claim_upgrade_required')
const awaitingClaim = computed(() => savedNeedsUpgrade.value || saved.value?.claim_state === 'claim_pending' || saved.value?.claim_state === 'conflict')
const draftStale = computed(() => !!workbench.value && (!!workbench.value.stale || !!account.value?.stale || account.value?.available === false || expired(account.value?.updated_at || workbench.value.updated_at)))
watch([savedAvailable, savedStale, institutional, awaitingClaim], () => { emit('availability', savedAvailable.value && !savedStale.value && !awaitingClaim.value); emit('institution', institutional.value) })
const orgTree = computed(() => buildOrgTree(preview.value?.org))
function samePair(a: { workbench_id: string; account_uid: string } | null | undefined, b: typeof a): boolean {
  return !!a && !!b && a.workbench_id === b.workbench_id && a.account_uid === b.account_uid
}
function when(value?: number | null) { return shanghaiStamp(value, '未提供更新时间') }
function changedWorkbench() { accountUid.value = ''; changedAccount() }
function changedAccount() { actionRequest++; syncPending.value = false; preview.value = null; notice.value = ''; error.value = '' }
async function load(refresh = false, silent = false) {
  if (busy.value || loading.value || catalogInFlight) return
  catalogInFlight = true
  const request = ++catalogRequest
  loading.value = !silent
  if (!silent) { error.value = ''; notice.value = '' }
  try {
    const response = await (refresh ? api.refreshImCatalog() : api.imCatalog())
    if (!response.ok || !response.data || !Array.isArray(response.data.workbenches)) throw Error(response.hint || '采集端目录读取失败')
    if (disposed || request !== catalogRequest) return
    const previous = saved.value, selected = response.data.selected
    if (previous && selected && (selected.version < previous.version
      || (selected.version === previous.version && !samePair(previous, selected)))) return
    const editing = !!workbenchId.value && !samePair(previous, {workbench_id:workbenchId.value, account_uid:accountUid.value})
    catalog.value = response.data
    if (response.data.contract === 'its-relay-path-v1' || response.data.directory_pending) institutional.value = true
    const listed = selected && response.data.workbenches.find(w => w.workbench_id === selected.workbench_id)?.accounts.find(a => a.account_uid === selected.account_uid)
    // A legacy-shaped poll for the same binding is not proof that the collector granted it.
    const previousClaim = selected && samePair(selected, previous) ? previous?.claim_state : undefined
    const sameBinding = selected?.version === previous?.version && (selected?.context_id == null || selected.context_id === previous?.context_id)
    const prior = previousClaim && !sameBinding ? 'claim_pending' : previousClaim
    const claim = listed && (foreignClaim(listed) || listed.claim_state === 'conflict') ? 'conflict'
      : selected?.claim_state ?? listed?.claim_state ?? prior ?? (listed?.claim && listed.claim.state !== 'legacy' ? 'claim_pending' : undefined)
    saved.value = selected && { ...selected, claim_state: claim }
    const changed = !samePair(previous, saved.value)
    if (saved.value) {
      const { wb: entry, account: item } = directorySaved.value
      if (item && !foreignClaim(item)) savedNickname.value = item.account_nick || ''
      else if (changed) savedNickname.value = ''
      if (!samePair(saved.value, imBoundAccount.value) || saved.value.version !== imBoundAccount.value?.version || (saved.value.context_id != null && saved.value.context_id !== imBoundAccount.value?.context_id)) {
        applyCollectorSelection(saved.value, { contacts: [], source: '', org: { departments: [], members: [] } })
      }
      if (!silent || (changed && !editing)) {
        workbenchId.value = entry ? saved.value.workbench_id : ''
        accountUid.value = item && !foreignClaim(item) ? saved.value.account_uid : ''
      }
    } else {
      if (!silent || previous) { workbenchId.value = ''; accountUid.value = '' }
      savedNickname.value = ''; clearImAccount()
    }
    if (workbench.value?.accounts.some(a => a.account_uid === accountUid.value && foreignClaim(a))) accountUid.value = ''
    if (previous && changed) notice.value = ''
    if (!silent || changed) preview.value = null
    if (response.data.refresh_error) error.value = response.data.refresh_error
    if (refresh) notice.value = '采集端目录已重新读取，请核对工作台、企点号及更新时间。'
  } catch (e) {
    if (!disposed && request === catalogRequest) {
      error.value = e instanceof Error ? e.message : '采集端目录读取失败'
      if (!silent) { catalog.value = null; workbenchId.value = ''; accountUid.value = ''; preview.value = null }
    }
  } finally { if (request === catalogRequest) { loading.value = false; catalogInFlight = false } }
}
async function connect() {
  if (busy.value || loading.value || !workbench.value || !account.value || draftBlocked.value || (institutional.value && draftStale.value)) return
  const original = saved.value
  const usesClaim = !!(account.value.claim_state || (account.value.claim && account.value.claim.state !== 'legacy') || (sameSelection.value && original?.claim_state))
  const pair = { workbench_id: workbenchId.value, account_uid: accountUid.value, version: saved.value?.version || 0 }
  const nickname = account.value.account_nick || ''
  const request = ++actionRequest
  // 保存跨过的目录读取属于先前绑定，回包不能重设当前账号或释放后一次读取的锁。
  catalogRequest++; catalogInFlight = false
  busy.value = true; error.value = ''; notice.value = ''; preview.value = null
  try {
    const response = await api.selectImBinding(pair)
    if (!response.ok || !response.data) throw Error(response.hint || '连接所选企点号失败')
    if (disposed || request !== actionRequest) return
    const binding = response.data.binding
    const claim = response.data.claim_state ?? binding.claim_state ?? (usesClaim ? 'claim_pending' : undefined)
    if (!samePair(pair, binding)) {
      // A switch can wait on release of the original account. Never install a proposed account's contacts.
      if (!original || !samePair(original, binding) || binding.version < original.version || (claim !== 'claim_pending' && claim !== 'conflict')) {
        throw Error('返回的账号或通讯录不属于所选工作台与企点号，请刷新目录重试')
      }
      saved.value = { ...binding, claim_state:binding.claim_state ?? claim }
      if (binding.version !== original.version || (binding.context_id != null && binding.context_id !== original.context_id)) {
        const contacts = samePair(binding, response.data.contacts) ? response.data.contacts : {contacts:[], source:'', org:{departments:[], members:[]}}
        applyCollectorSelection(binding, contacts)
        emit('saved')
      }
      notice.value = claim === 'conflict' ? `所选企点号未获采集授权，当前仍绑定 ${binding.account_uid}。`
        : `正在等待采集端确认换号，当前仍绑定 ${binding.account_uid}。`
      return
    }
    if (!samePair(binding, response.data.contacts)) throw Error('返回的账号或通讯录不属于所选工作台与企点号，请刷新目录重试')
    saved.value = { ...binding, claim_state:claim }; savedNickname.value = nickname
    preview.value = response.data.contacts
    applyCollectorSelection(response.data.binding, response.data.contacts)
    if (response.data.reset) notice.value = '已切换账号，旧工作区已归档，历史和待核对记录保留。'
    else if (claim) notice.value = response.data.send_ready === false ? '已登记所选工作台和企点号，保存时尚未收到发送会话确认。' : '已登记所选工作台和企点号。'
    else notice.value = response.data.connected === false ? '已保存工作台和企点号，已读取缓存通讯录；目录过期，尚未确认实时连接。' : '已保存选择并读取对应通讯录，发送仍须单独授权。'
    emit('saved')
  } catch (e) { if (!disposed && request === actionRequest) error.value = e instanceof Error ? e.message : '连接所选企点号失败' }
  finally {
    if (!disposed && request === actionRequest) { busy.value = false; void load(false, true) }
  }
}
function showBook(pair: CollectorSelection, raw: unknown, mismatch: string): CollectorContacts {
  const book = raw as CollectorContacts
  if (!samePair(pair, book)) throw Error(mismatch)
  preview.value = book
  return book
}
async function readSaved() {
  if (busy.value || loading.value || !saved.value) return
  const pair = { ...saved.value }, request = ++actionRequest
  busy.value = true; error.value = ''; notice.value = ''; preview.value = null
  try {
    const response = await api.imContacts()
    if (!response.ok || !response.data) throw Error(response.hint || '已选账号通讯录读取失败')
    if (disposed || request !== actionRequest || !samePair(pair, saved.value)) return
    showBook(pair, response.data, '通讯录不属于当前已选工作台与企点号，已忽略该响应')
    notice.value = '已读取当前已选账号的通讯录，未更换绑定。'
  } catch (e) { if (!disposed && request === actionRequest) error.value = e instanceof Error ? e.message : '已选账号通讯录读取失败' }
  finally { if (request === actionRequest) busy.value = false }
}
async function refreshContacts() {
  if (!saved.value || savedStale.value || !savedAvailable.value || busy.value || syncPending.value) return
  const pair = { ...saved.value }, request = ++actionRequest
  busy.value = true; error.value = ''
  try {
    const r = await api.imContacts(true)
    if (disposed || request !== actionRequest || !samePair(pair, saved.value)) return
    if (!r.ok || !r.data) throw Error(r.hint || '通讯录同步请求失败')
    const book = showBook(pair, r.data, '通讯录归属不一致')
    syncBaseline = { friends: book.friends_updated_at || 0, org: book.org_updated_at || 0 }
    syncDeadline = Date.now() + 65000; syncPending.value = true
    notice.value = '同步请求已提交，等待个人好友与机构组织架构的新版本；当前显示最近成功缓存。'
  } catch (e) { error.value = e instanceof Error ? e.message : '同步请求失败' }
  finally { busy.value = false }
}
async function pollSync() {
  if (syncReading || disposed || !syncPending.value || !saved.value) return
  if (Date.now() >= syncDeadline || savedStale.value) {
    syncPending.value = false; notice.value = savedStale.value ? '采集通道状态未确认，同步尚未完成。' : '尚未收到完整的新版本，请检查采集端状态；上次成功数据保留。'; return
  }
  const pair = { ...saved.value }, generation = actionRequest
  syncReading = true
  try {
    const r = await api.imContacts()
    if (disposed || generation !== actionRequest || !samePair(pair, saved.value) || !syncPending.value) return
    if (!r.ok) throw Error(r.hint || '读取同步结果失败')
    const book = showBook(pair, r.data, '同步结果归属不一致')
    if ((book.friends_updated_at || 0) > syncBaseline.friends && (book.org_updated_at || 0) > syncBaseline.org && ['ready', 'empty'].includes(book.org_state || '')) {
      syncPending.value = false; notice.value = '已收到新的个人好友与机构组织架构版本。'
    }
  } catch (e) { error.value = e instanceof Error ? e.message : '读取同步结果失败' }
  finally { syncReading = false }
}
defineExpose({ readDirectory: load })
onMounted(() => {
  if (props.autoLoad) void load()
  let ticks = 0
  timer = setInterval(() => {
    now.value = Date.now() / 1000
    if (institutional.value && ++ticks % 5 === 0) void load(false, true)
    if (syncPending.value) void pollSync()
  }, 1000)
})
onBeforeUnmount(() => { disposed = true; catalogRequest++; actionRequest++; syncPending.value = false; if (timer) clearInterval(timer) })
</script>

<template>
  <section class="collector-settings" aria-labelledby="collector-title" data-testid="collector-account-settings">
    <h3 id="collector-title">选择工作台与企点账号</h3>
    <p>从采集端已上报目录选择工作台，再选择该工作台内的企点号，读取该账号对应的通讯录。</p>
    <div v-if="saved" class="summary" data-testid="collector-current">
      <span>当前已选工作台：<b>{{ saved.workbench_id }}</b></span>
      <span>企点账号：<b>{{ savedNickname ? savedNickname + ' · ' : '' }}{{ saved.account_uid }}</b></span>
      <span v-if="savedNeedsUpgrade" class="warning">采集端升级后可选，当前绑定已保留，暂不可发送。</span>
      <span v-else-if="saved.claim_state === 'claim_pending'" class="warning">采集授权确认中，暂不可发送。</span>
      <span v-else-if="saved.claim_state === 'conflict'" class="warning">采集授权冲突，暂不可发送。</span>
      <span v-else-if="catalog?.directory_pending">当前绑定已保留，正在核对目录。</span>
      <span v-else-if="!savedAvailable" class="warning">已保存，目录暂不可用</span>
      <span v-else-if="savedStale" class="warning" data-testid="collector-offline">{{ institutional ? '采集通道心跳过期或未就绪，请检查文件中转连接' : '已保存，目录已过期' }}</span>
      <span v-else-if="saved.claim_state === 'claimed'">采集授权已确认，发送仍须单独授权。</span>
      <span v-else>目录有效 · {{ when(directorySaved.account?.updated_at || directorySaved.wb?.updated_at) }}</span>
    </div>
    <p v-else-if="!catalog?.directory_pending">尚未选择采集账号。选择目录中的工作台与企点号后连接。</p>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <p v-if="catalog?.directory_pending" role="status">正在读取采集端最新占用…</p>
    <p v-else-if="catalog?.note">{{ catalog.note }}</p>
    <p v-if="catalog && !catalog.directory_pending && !catalog.workbenches.length" class="warning">采集端尚未上报可用工作台目录，请确认采集端连接并刷新目录。已保存选择不会因此被清除。</p>
    <p>改选其他企点号后会释放原账号。切换工作区会归档旧询价，保留历史和待核对记录。</p>
    <form @submit.prevent="connect">
      <fieldset :disabled="loading || busy">
        <label>工作台<select v-model="workbenchId" name="collector-workbench" data-testid="collector-workbench" @change="changedWorkbench">
          <option value="" disabled>{{ loading ? '正在读取工作台目录…' : '请选择工作台' }}</option>
          <option v-for="wb in catalog?.workbenches || []" :key="wb.workbench_id" :value="wb.workbench_id">{{ wb.name ? wb.name + ' · ' : '' }}{{ wb.workbench_id }} · {{ wb.stale ? '目录过期' : '目录有效' }} · {{ when(wb.updated_at) }}</option>
        </select></label>
        <label>台内企点号<select v-model="accountUid" name="collector-account" data-testid="collector-account" :disabled="!workbench" @change="changedAccount">
          <option value="" disabled>{{ workbench ? '请选择该工作台内的企点号' : '请先选择工作台' }}</option>
          <option v-for="item in visibleAccounts" :key="item.account_uid" :value="item.account_uid" :disabled="cannotSelect(item)">{{ item.account_nick || '未提供昵称' }} · {{ item.account_uid }}{{ occupancyLabel(item) ? ' · ' + occupancyLabel(item) : '' }} · {{ workbench?.stale || item.stale ? '目录过期' : '目录有效' }} · {{ when(item.updated_at) }}</option>
        </select></label>
      </fieldset>
      <p v-if="workbench && !catalog?.directory_pending && !workbench.accounts.length" class="warning">此工作台尚未上报企点账号，请刷新采集端目录。</p>
      <p v-else-if="workbench && !catalog?.directory_pending && !visibleAccounts.length" class="warning">此工作台暂无可选择的企点账号，请刷新采集端目录。</p>
      <p v-if="draftBlocked && account" class="warning" role="status">{{ occupancyLabel(account) }}，请选择其他企点号。</p>
      <p v-if="draftStale" class="warning">{{ institutional ? '采集端当前收发状态未确认；请检查文件中转和原生登录状态，暂不能启用发送。' : '目录已过期，可保存选择并读取缓存；尚未确认采集端当前在线，不会因此启用发送。' }}</p>
      <div class="controls settings-actions">
        <button class="btn-primary" type="submit" data-testid="collector-connect" :disabled="loading || busy || !account || draftBlocked || (institutional && draftStale)">{{ saved?.claim_state && sameSelection ? '刷新当前账号发送会话' : '保存选择并读取对应通讯录' }}</button>
        <button class="btn-ghost" type="button" data-testid="collector-refresh" :disabled="loading || busy" @click="load(true)">刷新采集端目录</button>
        <button v-if="saved" class="btn-ghost" type="button" data-testid="collector-read-saved" :disabled="loading || busy" @click="readSaved">读取当前已选通讯录</button>
        <button v-if="institutional && saved" class="btn-ghost" type="button" data-testid="collector-sync-contacts" :disabled="busy || syncPending || savedStale || !savedAvailable" @click="refreshContacts">{{ syncPending ? '正在等待最新通讯录…' : '同步最新通讯录' }}</button>
      </div>
    </form>
    <div v-if="preview" class="preview" data-testid="collector-contacts">
      <h4>对应通讯录 · {{ preview.workbench_id }} / {{ preview.account_uid }}</h4>
      <p :class="{warning:preview.stale || savedStale}">{{ preview.stale || savedStale ? '过期缓存，尚未确认实时连接' : '已读取' }} · {{ when(preview.updated_at) }}</p>
      <p data-testid="collector-org-status" :class="{warning:preview.org_state !== 'ready'}">{{ orgReadNotice(preview.org, preview) }}<span v-if="preview.org_error"> · {{ preview.org_error }}</span></p>
      <OrgTree v-if="orgTree.length" :nodes="orgTree" />
      <div v-if="preview.contacts?.length" class="people">
        <button v-for="person in preview.contacts" :key="person.uin" class="person" :class="{chosen:imTarget?.uin===person.uin}" type="button" :disabled="institutional && savedStale" @click="selectImTarget(person)">{{ person.name }} · {{ person.uin }}</button>
      </div>
      <p v-if="!orgTree.length && !preview.contacts?.length">该账号对应的通讯录暂未包含联系人或组织架构。</p>
    </div>
  </section>
</template>

<style scoped>
.collector-settings{margin:20px 0 24px;padding:18px;border:1px solid #e8e2dc;border-radius:10px}
h3{margin:0 0 12px}h4{margin:0 0 10px}p{color:#70665e;line-height:1.7;overflow-wrap:anywhere}.summary{display:flex;flex-wrap:wrap;gap:12px;padding:12px;background:#faf8f5;border-radius:8px}.summary span{overflow-wrap:anywhere}
fieldset{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;border:0;padding:0;margin:18px 0}label{min-width:0;display:flex;flex-direction:column;gap:8px;font-weight:600}select{box-sizing:border-box;width:100%;min-width:0;min-height:42px;padding:10px 12px;border:1px solid #d9d0c8;border-radius:7px;background:#fff;color:#2B2320;font:inherit;font-weight:400}select:focus{outline:2px solid #b01c24;outline-offset:1px}
.controls,.people{display:flex;flex-wrap:wrap;gap:10px;margin:16px 0}.preview{padding:16px;border:1px solid #ded7cf;border-radius:8px}.preview h4{overflow-wrap:anywhere}.person{border:1px solid #dacfc6;background:#faf8f5;color:#5c5148}.person.chosen{background:#b01c24;color:#fff;border-color:#b01c24}
@media(max-width:720px){fieldset{grid-template-columns:minmax(0,1fr)}}
</style>
<style scoped src="./settingsControls.css"></style>
