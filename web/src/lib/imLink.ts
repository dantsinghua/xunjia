/** 当前采集端。意向询价和机器人监控读同一份：测试通过的那一条。 */
import { computed, ref, watch } from 'vue'
import { authFetch } from './http'
import { setChannelContext } from './channelContext'

import { asOrg, buildOrgTree, type ImOrg, type OrgStatus } from './orgTree'
export { buildOrgTree, visibleOrgBranch, orgEmptyLabel, orgReadNotice } from './orgTree'
export type { ImOrg, OrgStatus, OrgTreeNode, OrgDepartment, OrgMember, VisibleOrgNode } from './orgTree'

export interface ImAccount {
  id: string
  label: string
  self_uid: string
  state: string
  account_nick?: string
}
export interface ImPerson { uin: string; name: string; remark: string }
export interface ImLink {
  context_id?: string
  id: string
  name: string
  mode: 'local' | 'lan' | 'public' | 'oss' | 'mail'
  mode_label: string
  account_id: string
  workbench_id?: string
  account_uid?: string
  account_nick?: string
  catalog_stale?: boolean
  endpoint: string
  callback_url: string
  secret_set: boolean
  tested: boolean
  tested_at: string | null
  test_note: string
  account: ImAccount | null
  contacts: ImPerson[]
  contacts_source: string
  active: boolean
  kicked_by: string
  displaced: string[]
  form: Record<string, Record<string, unknown>>
}

/** 服务端旧档案可能没有展示名；只补通道标签，不改变连接状态。 */
export function imModeLabel(link: ImLink): string {
  const labels: Record<ImLink['mode'], string> = { local: '本机通道', lan: '局域网通道', public: '公网上报', oss: '文件中转', mail: '邮件通道' }
  return link.mode_label?.trim() || labels[link.mode] || link.name || '采集通道'
}

export const imLinks = ref<ImLink[]>([])
export const imHints = ref<Record<string, string>>({})
export const imContacts = ref<ImPerson[]>([])
export const imOrgStatus = ref<OrgStatus>({org_state:'unreported'})
export const imOrg = ref<ImOrg>({ departments: [], members: [] })
export const imTarget = ref<ImPerson | null>(null)

export const orgTree = computed(() => buildOrgTree(imOrg.value))
export const orgEmpty = computed(() => imOrg.value.departments.length === 0 && imOrg.value.members.length === 0)

function applyLinkBook(cur: ImLink | null | undefined) {
  imContacts.value = cur?.contacts || []
  imContactSource.value = cur?.contacts_source || ''
  imOrg.value = { departments: [], members: [] }
  imOrgStatus.value = { org_state: 'unreported' }
  imTarget.value = null
}

export function selectImTarget(person: ImPerson): void {
  imTarget.value = person
}
export const imContactSource = ref('')
export const imFeedError = ref('')
export const imHealthError = ref('')
export function clearImState() {
  linkGeneration++; imBinding.value = null; imLinks.value = []; imHints.value = {}; applyLinkBook(null); imFeedError.value = ''; imHealthError.value = ''
}
export interface BoundAccount { context_id?: string; account_uid: string; workbench_id: string; id?: string; version?: number; account_nick?: string }
export const imBinding = ref<BoundAccount | null>(null)
export const imBoundAccount = computed<BoundAccount | null>(() => {
  const link = imLinks.value.find(x => x.active && (x.account_uid || x.account?.self_uid))
  return link ? { context_id:link.context_id, id:link.id, account_uid:link.account_uid || link.account?.self_uid || '', workbench_id:link.workbench_id || '', account_nick:link.account_nick, version:(link as ImLink & {version?:number}).version } : imBinding.value
})
watch(imBoundAccount, value => setChannelContext(value?.context_id || ''), { immediate: true, flush: 'sync' })
export function setImBinding(raw: unknown, accountUid: string | null): void {
  const b = raw && typeof raw === 'object' ? raw as Record<string,unknown> : {}
  const next = accountUid ? { context_id:String(b.context_id || ''), account_uid:accountUid, workbench_id:String(b.workbench_id || ''), version:typeof b.version === 'number' ? b.version : undefined } : null
  if (bindingIdentity(next) !== bindingIdentity()) {
    linkGeneration++
    imLinks.value = []
    applyLinkBook(null)
  }
  imBinding.value = next
}
export const imCurrent = computed(() => imLinks.value.find(x => x.active && x.tested) || null)
export const imReady = computed(() => imLinks.value.filter(x => x.tested))

/** 展示用登录昵称和企点号。不使用内部账号 id，也不使用可编辑备注。 */
export function imIdentity(link: ImLink | null | undefined): { nick: string; uid: string } {
  if (!link) return { nick: '', uid: '' }
  const nick = link.account_nick || link.account?.account_nick || ''
  const uid = link.account_uid || link.account?.self_uid || ''
  return { nick, uid }
}

export function imIdentityText(link: ImLink | null | undefined): string {
  const { nick, uid } = imIdentity(link)
  return [nick, uid].filter(Boolean).join(' · ')
}

let linkGeneration = 0
export async function loadImLinks() {
  const request = ++linkGeneration
  const previous = `${imCurrent.value?.id}:${imIdentity(imCurrent.value).uid}:${imCurrent.value?.workbench_id}`
  const r = await authFetch('/api/im/links')
  const data = await r.json()
  if (!r.ok || data.ok === false) throw new Error(data.hint || '读通道失败')
  if (request !== linkGeneration) return
  imLinks.value = data.data.links || []
  if (!imLinks.value.some(link => link.active)) clearImAccount()
  imHealthError.value = ''
  imHints.value = data.hints || {}
  if (previous !== `${imCurrent.value?.id}:${imIdentity(imCurrent.value).uid}:${imCurrent.value?.workbench_id}`) applyLinkBook(imCurrent.value)
}

export async function activateIm(id: string) {
  const request = ++linkGeneration
  const r = await authFetch('/api/im/links/' + id + '/activate', { method: 'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({expected_version:(imLinks.value.find(l=>l.id===id) as ImLink & {version?:number} | undefined)?.version}) })
  const data = await r.json()
  if (!r.ok || data.ok === false) throw new Error(data.hint || '切换失败')
  if (request !== linkGeneration) return
  imLinks.value = data.data.links || []
  applyLinkBook(imLinks.value.find(x => x.active && x.tested))
}

function bindingIdentity(selected: BoundAccount | null = imBoundAccount.value): string {
  return JSON.stringify([selected?.workbench_id, selected?.account_uid, selected?.version, selected?.context_id])
}

export function clearImAccount(): void {
  linkGeneration++
  imLinks.value = []; imBinding.value = null
  imContacts.value = []; imOrg.value = { departments: [], members: [] }
  imOrgStatus.value = {}; imContactSource.value = ''; imTarget.value = null
  imFeedError.value = ''; setChannelContext('')
}

/** Apply the server-confirmed pair before any channel/contact reload can return. */
export function applyCollectorSelection(binding: BoundAccount, contacts: { contacts: ImPerson[]; source: string; org: ImOrg } & OrgStatus): void {
  linkGeneration++
  imLinks.value = []
  setImBinding(binding, binding.account_uid)
  imContacts.value = contacts.contacts || []
  imContactSource.value = contacts.source || ''
  imOrg.value = asOrg(contacts.org)
  imOrgStatus.value = { org_state: contacts.org_state, org_updated_at: contacts.org_updated_at, org_error: contacts.org_error }
  imTarget.value = null
  imFeedError.value = ''
}

let bookRequest = 0
export async function refreshImContacts(refresh = false, signal?: AbortSignal) {
  const selected = bindingIdentity()
  const request = ++bookRequest
  const r = await authFetch('/api/im/contacts' + (refresh ? '?refresh=1' : ''), {signal})
  const data = await r.json()
  if (!r.ok || data.ok === false) throw new Error(data.hint || '读通讯录失败')
  signal?.throwIfAborted()
  if (request !== bookRequest || selected !== bindingIdentity()) throw new Error('当前采集账号已变化，已忽略旧通讯录响应')
  const pair = imBoundAccount.value
  if ((data.data.workbench_id && data.data.workbench_id !== pair?.workbench_id)
      || (data.data.account_uid && data.data.account_uid !== pair?.account_uid)) throw new Error('通讯录不属于当前工作台与企点账号')
  const org = asOrg(data.data.org)
  const incomplete = !data.data.org_state || ['unreported', 'error'].includes(data.data.org_state)
  const contacts = data.data.contacts
  // A null publication timestamp denotes a missing friends snapshot. Older responses omit the field.
  if (Array.isArray(contacts) && (contacts.length || data.data.friends_updated_at !== null)) imContacts.value = contacts
  imContactSource.value = data.data.source || ''
  if (!incomplete || org.departments.length || org.members.length) imOrg.value = org
  imOrgStatus.value = { org_state: data.data.org_state, org_updated_at: data.data.org_updated_at, org_error: data.data.org_error }
  return { ...data.data, org: imOrg.value, contacts: imContacts.value } as { source: string; contacts: ImPerson[]; org: ImOrg; name: string; account_id: string } & OrgStatus
}
