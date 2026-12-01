import { shanghaiStamp } from './format'
export interface OrgDepartment { id: string; parent_id: string; name: string; order: number }
export interface OrgMember {
  uin: string
  name: string
  account: string
  department_id: string
  order: number
}
export interface ImOrg { departments: OrgDepartment[]; members: OrgMember[] }
export interface OrgTreeNode {
  id: string
  name: string
  order: number
  children: OrgTreeNode[]
  members: OrgMember[]
}
export interface OrgStatus { org_state?: 'ready' | 'empty' | 'unreported' | 'error'; org_updated_at?: number | null; org_error?: string }

function orderOf(value: unknown): number {
  const n = Number(value)
  return Number.isFinite(n) ? n : 0
}
const byOrder = (a: { order: number }, b: { order: number }) => a.order - b.order
const trimmed = (value: unknown) => String(value || '').trim()

/** 把平铺的部门和成员收成树。同一个人在多个部门会有多行，各挂各的。空部门号进「未分组」。 */
export function buildOrgTree(org: ImOrg | null | undefined): OrgTreeNode[] {
  const departments = Array.isArray(org?.departments) ? org.departments : []
  const byId = new Map<string, OrgTreeNode>()
  for (const item of departments) {
    const id = trimmed(item?.id)
    if (id && !byId.has(id)) {
      byId.set(id, { id, name: trimmed(item.name) || id, order: orderOf(item.order), children: [], members: [] })
    }
  }

  // parentOf 只保存真实父部门。representative 只用于环检测，可压缩查找路径。
  const parentOf = new Map<string, string>()
  const representative = new Map<string, string>()
  function rootOf(id: string) {
    let parent = representative.get(id)
    while (parent !== undefined) {
      const next = representative.get(parent) ?? parent
      representative.set(id, next)
      id = next
      parent = representative.get(id)
    }
    return id
  }
  for (const item of departments) {
    const id = trimmed(item?.id)
    if (!byId.has(id) || parentOf.has(id)) continue
    const parent = trimmed(item.parent_id)
    if (!byId.has(parent)) continue
    const root = rootOf(parent)
    if (root === id) continue
    parentOf.set(id, parent)
    representative.set(id, root)
  }

  const roots: OrgTreeNode[] = []
  for (const node of byId.values()) {
    const parent = byId.get(parentOf.get(node.id) ?? '')
    const siblings = parent?.children ?? roots
    siblings.push(node)
  }
  const ungrouped: OrgMember[] = []
  for (const item of Array.isArray(org?.members) ? org.members : []) {
    const uin = trimmed(item?.uin)
    if (!uin) continue
    const department_id = trimmed(item.department_id)
    const members = byId.get(department_id)?.members ?? ungrouped
    members.push({ uin, name: trimmed(item.name) || uin, account: String(item.account || ''), department_id, order: orderOf(item.order) })
  }
  // ES2019 起 sort 保证同序元素保持输入顺序；排序对象均为本次建树新建的数组。
  for (const node of byId.values()) {
    node.children.sort(byOrder)
    node.members.sort(byOrder)
  }
  roots.sort(byOrder)
  if (ungrouped.length) {
    roots.push({ id: 'ungrouped', name: '未分组', order: Infinity, children: [], members: ungrouped.sort(byOrder) })
  }
  return roots
}

export interface VisibleOrgNode {
  id: string
  name: string
  opened: boolean
  childCount: number
  memberCount: number
  members: OrgMember[]
  children: VisibleOrgNode[]
}

export function visibleOrgBranch(nodes: OrgTreeNode[], openIds: string[]): VisibleOrgNode[] {
  const open = new Set(openIds)
  const map = (node: OrgTreeNode): VisibleOrgNode => {
    const opened = open.has(node.id)
    return {
      id: node.id,
      name: node.name,
      opened,
      childCount: node.children.length,
      memberCount: node.members.length,
      members: opened ? node.members : [],
      children: opened ? node.children.map(map) : [],
    }
  }
  return (nodes || []).map(map)
}

export function asOrg(raw: unknown): ImOrg {
  const obj = raw && typeof raw === 'object' ? raw as ImOrg : { departments: [], members: [] }
  return {
    departments: Array.isArray(obj.departments) ? obj.departments : [],
    members: Array.isArray(obj.members) ? obj.members : [],
  }
}

export function orgEmptyLabel(org: ImOrg | null | undefined, status?: OrgStatus): string {
  if (org?.departments?.length || org?.members?.length) return ''
  if (status?.org_state === 'error') return '组织架构读取失败，请检查采集端组织读取配置'
  if (status?.org_state === 'empty' || status?.org_state === 'ready') return '采集端已读取，组织架构为空'
  return '工作台尚未收到组织架构'
}
export function orgReadNotice(org: ImOrg | null | undefined, status?: OrgStatus): string {
  if ((status?.org_state === 'error' || status?.org_state === 'unreported') && (org?.departments?.length || org?.members?.length)) {
    const stamp = status.org_updated_at
    return (status.org_state === 'error' ? '组织架构本次读取失败' : '工作台本次未收到组织架构') +
      '，显示上次成功缓存' + (stamp ? ' · ' + shanghaiStamp(stamp) : '')
  }
  return orgEmptyLabel(org, status) || (org?.departments?.length ? `已读取组织架构，${org.departments.length} 个部门` : '已读取组织架构')
}
