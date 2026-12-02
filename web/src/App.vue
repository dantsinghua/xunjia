<script setup lang="ts">
/** 壳:ConfigProvider(南银主题) → a-app → 顶栏、当前登录身份与 router-view。
 *  还原设计稿 现券询价机器人.dc.html 的 header。 */
import { computed, onBeforeUnmount, onMounted, provide, ref } from 'vue'
import { App as AntApp, ConfigProvider } from 'ant-design-vue'
import zhCN from 'ant-design-vue/es/locale/zh_CN'
import { useRoute, useRouter } from 'vue-router'
import { antdTheme } from './theme'
import { clearImState, imBoundAccount, setImBinding } from './lib/imLink'
import { AUTH_CHANGE_KEY, AUTH_TOKEN_KEY, LOGIN_PENDING_KEY, HttpError, authChangeId, authToken, replaceAuthToken, requestJson, revokeAuthToken, setAuthUserId } from './lib/http'
import { appPath } from './lib/appBase'
import { shanghaiDateTime } from './lib/format'

import LoginGate from "./components/LoginGate.vue"
import { consumeSsoLocation, type SsoProof } from "./lib/sso"

const route = useRoute()
const router = useRouter()
const portalFailure = ref(false)
const authReady = ref(false)
const authBusy = ref(false)
const loggingOut = ref(false)
const authError = ref('')
const identity = ref<{user_id:string;display_name:string;account_uid:string|null;binding:unknown}|null>(null)
provide('authenticatedDisplayName', computed(() => identity.value?.display_name?.trim() || ''))
provide('authenticatedUserId', computed(() => identity.value?.user_id || ''))
let sessionRevision = 0
let observedToken = authToken()
let displayedToken = ''
let pendingReplacement: { revision: number; epoch: string } | null = null

function clearIdentity() {
  displayedToken = ''
  identity.value = null
  authReady.value = false
  clearImState()
  setAuthUserId('')
}

function followSharedSession() {
  observedToken = authToken()
  if (observedToken) { sessionStorage.removeItem(LOGIN_PENDING_KEY); void authenticate() }
  else expired()
}

async function authenticate(provided?: SsoProof | {password:string}, destination?: string, entry?: ReturnType<typeof consumeSsoLocation>) {
  const revision = ++sessionRevision
  const current = () => revision === sessionRevision
  const expected = observedToken, epoch = authChangeId()
  let candidate = '', replacing = false
  let fromPortal = false
  authBusy.value = true
  loggingOut.value = false
  authError.value = ''
  clearIdentity()
  try {
    await router.isReady()
    if (!current()) return
    const incoming = entry ?? (provided ? { present: false, proof: null } : consumeSsoLocation())
    fromPortal = incoming.present
    replacing = !!provided || fromPortal
    if (replacing) {
      pendingReplacement = {revision, epoch}
      sessionStorage.setItem(LOGIN_PENDING_KEY, fromPortal ? 'portal' : 'login')
      portalFailure.value = false
    }
    if (fromPortal) await router.replace(location.hash.slice(1) || '/')
    if (!current()) return
    if (authToken() !== expected || authChangeId() !== epoch) { followSharedSession(); return }
    if (!replacing && sessionStorage.getItem(LOGIN_PENDING_KEY)) {
      portalFailure.value = sessionStorage.getItem(LOGIN_PENDING_KEY) === 'portal'
      authError.value = portalFailure.value ? '上次门户登录未完成，请从门户重新进入' : '上次登录未完成，请重新登录'
      return
    }
    if (replacing) {
      const proof = provided || incoming.proof
      if (!proof) throw new Error('门户登录参数不完整，请从门户重新进入')
      const path = 'password' in proof ? "/api/auth/fixed-login" : "/api/auth/business-sso"
      const response = await requestJson<{ok:boolean;token?:string;hint?:string}>(path, {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(proof),
      }, expected)
      if (response.ok !== true || !response.token?.trim()) throw new Error(response.hint || '登录失败')
      candidate = response.token
    }
    if (!current() || (!candidate && !expected)) return
    const token = candidate || expected
    const me = await requestJson<{ok:boolean;hint?:string;data:NonNullable<typeof identity.value>}>('/api/auth/me', {}, token)
    if (!current()) return
    if (!me.ok || typeof me.data?.user_id !== 'string' || !me.data.user_id.trim()) {
      throw new Error(me.hint || '身份验证失败，请重新登录')
    }
    // A second tab may finish while this exchange or /me is in flight.
    if (!await replaceAuthToken(expected, token, current, candidate ? {epoch,allowExpired:true} : undefined) || authToken() !== token) {
      if (current()) followSharedSession()
      return
    }
    if (!current()) return
    sessionStorage.removeItem(LOGIN_PENDING_KEY)
    observedToken = displayedToken = token
    identity.value = me.data
    setImBinding(me.data.binding, me.data.account_uid)
    setAuthUserId(me.data.user_id, token)
    authReady.value = true
    portalFailure.value = false
    if (destination && ['/quote','/monitor','/chat','/link'].includes(destination)) await router.replace(destination)
  } catch (error) {
    if (!current()) return
    if ((authToken() && authToken() !== expected) || authChangeId() !== epoch) { followSharedSession(); return }
    // If the exchange failed, retain the captured bearer until its revocation is confirmed.
    // The per-tab pending marker contains no credential and prevents restoring it on refresh.
    const invalid = error instanceof HttpError && error.status === 401
    if (expected && (replacing ? !!candidate || await revokeAuthToken(expected) : invalid)) {
      try { await replaceAuthToken(expected, '', current) }
      catch { /* The per-tab gate still blocks restoring a failed replacement. */ }
    }
    if (!current()) return
    observedToken = authToken()
    portalFailure.value = fromPortal
    authError.value = error instanceof Error ? error.message : '登录失败，请重试'
  } finally {
    if (candidate && candidate !== authToken()) void revokeAuthToken(candidate)
    if (pendingReplacement?.revision === revision) pendingReplacement = null
    if (current()) authBusy.value = false
  }
}

function expired() {
  sessionRevision++
  loggingOut.value = false
  observedToken = authToken()
  authBusy.value = false
  clearIdentity()
  authError.value = '登录已失效，请重新登录或从门户进入'
}

async function logout() {
  const revision = ++sessionRevision, token = displayedToken, epoch = authChangeId()
  loggingOut.value = !!token
  pendingReplacement = null
  // Returning from a failed portal opens the local login form; its prior bearer stays quarantined.
  sessionStorage.setItem(LOGIN_PENDING_KEY, 'login')
  authBusy.value = false
  clearIdentity()
  authError.value = ''
  portalFailure.value = false
  if (!token) { observedToken = authToken(); return }
  try {
    void revokeAuthToken(token)
    await replaceAuthToken(token, '', () => revision === sessionRevision, {epoch,allowExpired:true})
  } catch {
    if (revision === sessionRevision) authError.value = '无法同步登出状态，请刷新后重新验证'
    return
  } finally {
    if (revision === sessionRevision) loggingOut.value = false
  }
  if (revision !== sessionRevision) return
  sessionStorage.removeItem(LOGIN_PENDING_KEY)
  if (authToken()) followSharedSession()
  else observedToken = ''
}

function reconcileSharedSession(force = false) {
  const token = authToken(), pending = pendingReplacement
  if (!force && pending?.revision === sessionRevision && !token && authChangeId() === pending.epoch) {
    return  // Another tab saw the old bearer's 401 before our exchange response arrived.
  }
  if (!force && token === observedToken && (!pending || authChangeId() === pending.epoch)) return
  if (portalFailure.value && !authBusy.value) { observedToken = token; return }
  followSharedSession()
}

function storageChanged(event: StorageEvent) {
  if (event.key === AUTH_TOKEN_KEY || event.key === AUTH_CHANGE_KEY || event.key === null) {
    reconcileSharedSession(event.key === null)
  }
}
function expiredRequest() {
  if (pendingReplacement?.revision === sessionRevision && !authToken() && authChangeId() === pendingReplacement.epoch) return
  expired()
}
function reconcileVisibleSession() { if (!document.hidden) reconcileSharedSession() }
function portalNavigation() {
  const incoming = consumeSsoLocation()
  if (incoming.present) void authenticate(undefined, undefined, incoming)
}

const now = ref('')
let timer: number | undefined

const NAVS = [
  { label: '意向询价', path: '/quote' },
  { label: '机器人监控', path: '/monitor' },
  { label: '智能问答', path: '/chat' },
  { label: '系统设置', path: '/link' },
]
const activePath = computed(() => route.path)

function tick() { now.value = shanghaiDateTime() }
onMounted(() => {
  tick()
  timer = window.setInterval(tick, 1000)
  window.addEventListener('xj-auth-expired', expiredRequest)
  window.addEventListener('storage', storageChanged)
  window.addEventListener('hashchange', portalNavigation)
  window.addEventListener('pageshow', reconcileVisibleSession)
  document.addEventListener('visibilitychange', reconcileVisibleSession)
  void authenticate()
})
onBeforeUnmount(() => {
  sessionRevision++
  if (timer) clearInterval(timer)
  window.removeEventListener('xj-auth-expired', expiredRequest)
  window.removeEventListener('storage', storageChanged)
  window.removeEventListener('hashchange', portalNavigation)
  window.removeEventListener('pageshow', reconcileVisibleSession)
  document.removeEventListener('visibilitychange', reconcileVisibleSession)
})
</script>

<template>
  <ConfigProvider :locale="zhCN" :theme="antdTheme">
    <AntApp>
      <div class="shell" :class="{ 'settings-shell': route.path === '/link' }">
        <!-- 背景动画光斑 -->
        <div class="bg-blobs">
          <div class="blob a" />
          <div class="blob b" />
          <div class="blob c" />
        </div>

        <header class="mast">
          <div class="brand">
            <img :src="appPath('/logo.png')" alt="南银理财" class="logo" />
            <span class="divider" />
            <span class="title">询价工作台</span>
          </div>
          <nav class="nav">
            <router-link
              v-for="nv in NAVS" :key="nv.path" :to="nv.path"
              class="nav-btn" :class="{ active: activePath === nv.path }">
              {{ nv.label }}
            </router-link>
          </nav>
          <div class="right">
            <span class="online">
              <span class="dot" />
              <b>{{ identity?.display_name || '未登录' }}</b>
            </span>
            <button v-if="authReady" type="button" class="logout" :disabled="authBusy" @click="logout">退出登录</button>
            <div class="meta">
              <div class="sub">现券交易台 · 内部系统</div>
              <div class="clock mono">{{ now }}</div>
            </div>
          </div>
        </header>

        <main class="pane">
          <router-view v-if="authReady" />
          <p v-else-if="loggingOut" role="status">正在退出登录…</p>
          <LoginGate v-else :busy="authBusy" :error="authError" :portal-failure="portalFailure" @login="authenticate" @fixed-login="password => authenticate({password})" @retry="authenticate()" @reset="logout" />
        <p v-if="authReady && !imBoundAccount?.account_uid && route.path !== '/link'" role="alert" style="text-align:center">当前本人账号尚未绑定企点，发送功能不可用。</p>
        </main>
      </div>
    </AntApp>
  </ConfigProvider>
</template>

<style scoped>
.shell { min-height: 100vh; position: relative; overflow: clip; }
/* ⚠️ 光斑动画已停用(2026-09-19)。这三个 blob 在 .board/.dock 的 backdrop-filter
   身后,只要它们动,整张表格区域的 blur 就要逐帧重算 —— 空闲时也压着渲染进程不睡。
   静止后 Chromium 能缓存 backdrop,玻璃质感不变。要恢复动画请先去掉 .board 的
   backdrop-filter,二者不能并存。 */
.bg-blobs { position: fixed; inset: 0; pointer-events: none; z-index: 0; }
.blob { position: absolute; border-radius: 50%; }
.blob.a { top: -120px; right: -80px; width: 520px; height: 520px; background: radial-gradient(circle, rgba(176, 28, 36,.14), transparent 65%); filter: blur(40px); /* 动画停用:见下方注释 */ }
.blob.b { bottom: -160px; left: -100px; width: 620px; height: 620px; background: radial-gradient(circle, rgba(198,141,88,.13), transparent 65%); filter: blur(48px);  }
.blob.c { top: 40%; left: 35%; width: 380px; height: 380px; background: radial-gradient(circle, rgba(176, 28, 36,.07), transparent 60%); filter: blur(36px);  }

.mast {
  position: sticky; top: 0; z-index: 50; height: 66px; box-sizing: border-box;
  display: flex; align-items: center; gap: 20px; flex-wrap: nowrap; white-space: nowrap;
  padding: 0 28px; background: rgba(250,248,244,.62);
  backdrop-filter: blur(18px) saturate(1.4); -webkit-backdrop-filter: blur(18px) saturate(1.4);
  border-bottom: 1px solid rgba(176, 28, 36,.14); box-shadow: 0 4px 24px rgba(43,35,32,.06);
}
.brand { display: flex; align-items: center; gap: 18px; flex: none; }
.logo { height: 42px; width: auto; display: block; }
.divider { width: 1px; height: 34px; background: rgba(176, 28, 36,.18); }
.title { font-weight: 700; font-size: 20px; letter-spacing: 1px; color: #2B2320; }

.nav { display: flex; gap: 6px; margin: 0 auto; flex: none; }
.nav-btn {
  cursor: pointer; border: none; font-size: 14.5px; font-weight: 500; letter-spacing: 1px;
  padding: 9px 22px; border-radius: 999px; white-space: nowrap; transition: all .25s;
  background: transparent; color: #5C5148;
}
.nav-btn:hover { transform: translateY(-1px); color: #B01C24; }
.nav-btn.active {
  color: #fff; background: linear-gradient(135deg, #C2333B, #8E1620);
  box-shadow: 0 0 16px rgba(176, 28, 36,.5), 0 4px 12px rgba(138,40,35,.3);
  /* glowPulse 已停用:box-shadow 动画不可合成,60fps 样式重算烧一整天,换静态光晕 */
}

.right { display: flex; align-items: center; gap: 12px; flex: none; font-size: 12.5px; color: #6E6258; }
.online {
  display: inline-flex; align-items: center; gap: 6px; padding: 5px 12px; border-radius: 999px;
  background: rgba(255,255,255,.55); border: 1px solid rgba(176, 28, 36,.14); backdrop-filter: blur(8px);
}
.logout { border:1px solid #dacfc6; border-radius:7px; padding:5px 8px; background:transparent; cursor:pointer; }
.online .dot { width: 7px; height: 7px; border-radius: 50%; background: #3DA65E; box-shadow: 0 0 8px rgba(61,166,94,.8); }  /* dotPulse 同理停用 */
.online b { color: #2B2320; font-weight: 600; }
.meta { text-align: right; line-height: 1.35; }
.meta .sub { font-size: 10.5px; color: #A89C90; }
.meta .clock { font-variant-numeric: tabular-nums; font-weight: 500; }

.pane { position: relative; z-index: 1; }
@media (max-width:760px) {
  .settings-shell .mast { overflow-x:auto; gap:12px; padding:0 12px; }
  .settings-shell .brand { gap:10px; }
  .settings-shell .logo { height:32px; }
  .settings-shell .divider, .settings-shell .meta { display:none; }
  .settings-shell .title { font-size:16px; }
  .settings-shell .nav-btn { padding:9px 12px; font-size:13px; }
}
</style>
