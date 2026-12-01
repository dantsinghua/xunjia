import { computed, type Ref } from 'vue'
import { imContacts, imOrg, orgTree, type OrgTreeNode, type VisibleOrgNode } from './imLink'

export type FlatRow =
  | (Pick<VisibleOrgNode, 'id' | 'name' | 'opened' | 'childCount' | 'memberCount'> & { kind: 'dept'; depth: number })
  | { kind: 'person'; id: string; depth: number; name: string; uin: string }

/** 询价收件人目录:当前账号的好友与组织架构,按关键字过滤,组织树只展开用户打开的部门。 */
export function useRecipientDirectory(query: Ref<string>, openIds: Ref<Set<string>>) {
  const needle = computed(() => query.value.trim())
  const friends = computed(() => {
    const n = needle.value
    return imContacts.value.filter(p => p.uin && (!n || p.name.includes(n) || p.uin.includes(n)))
  })
  const bookEmpty = computed(() => imContacts.value.length === 0 && imOrg.value.departments.length === 0 && imOrg.value.members.length === 0)

  function walk(nodes: (OrgTreeNode | VisibleOrgNode)[], depth: number): FlatRow[] {
    const rows: FlatRow[] = []
    // 只遍历展开的部门，直接构建显示行；同人在不同部门各占一行。
    function append(branch: typeof nodes, level: number) {
      for (const node of branch) {
        const { id, name, children, members } = node
        const { opened, childCount, memberCount } = 'opened' in node ? node :
          { opened: openIds.value.has(id), childCount: children.length, memberCount: members.length }
        rows.push({ kind: 'dept', id, depth: level, name, opened, childCount, memberCount })
        if (!opened) continue
        for (const member of members) {
          rows.push({ kind: 'person', id: id + ':' + member.uin + ':' + member.order,
            depth: level + 1, name: member.name, uin: member.uin })
        }
        append(children, level + 1)
      }
    }
    append(nodes, depth)
    return rows
  }

  const orgRows = computed(() => walk(orgTree.value, 0))
  const orgHits = computed(() => {
    const n = needle.value
    if (!n) return []
    const depts = new Map(imOrg.value.departments.map(d => [d.id, d.name]))
    const seen = new Set<string>()
    const found: { uin: string; name: string; dept: string }[] = []
    for (const member of imOrg.value.members) {
      if (!member.uin || seen.has(member.uin)) continue
      const account = member.account || ''
      if (!member.name.includes(n) && !member.uin.includes(n) && !account.includes(n)) continue
      seen.add(member.uin)
      found.push({ uin: member.uin, name: member.name || member.uin, dept: depts.get(member.department_id) || '' })
    }
    return found
  })

  function personName(uin: string): string {
    const friend = imContacts.value.find(p => p.uin === uin)
    if (friend?.name) return friend.name
    const member = imOrg.value.members.find(m => m.uin === uin)
    return member?.name || uin
  }
  return { needle, friends, bookEmpty, orgRows, orgHits, personName }
}
