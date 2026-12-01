import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'
import ts from 'typescript'
import { parse } from '@vue/compiler-sfc'

// Exercise the real confirmation and dispatch functions while the dialog promise is pending.
const file = new URL('../src/pages/Monitor.vue', import.meta.url)
const source = parse(readFileSync(file, 'utf8')).descriptor.scriptSetup!.content
const tree = ts.createSourceFile('Monitor.ts', source, ts.ScriptTarget.ESNext, true)
const functions = new Set(['confirmPause', 'pauseSession', 'changeHandoff', 'handoffScope'])
const code = tree.statements.filter(s => ts.isFunctionDeclaration(s) && s.name && functions.has(s.name.text))
assert.equal(code.length, functions.size)
const compiled = ts.transpile(code.map(statement => statement.getText(tree)).join('\n'))

for (const change of ['peer', 'binding', 'none']) {
  test(`manual handoff keeps the confirmed session when context changes: ${change}`, async () => {
    const peer = (id: string) => ({ id, name: id, bonds: [{ code: 'bond', name: 'bond', sessionId: id + '-session' }] })
    const selected = { value: peer('first') }
    const calls: string[] = []
    let binding = 'original', approve!: (confirmed: boolean) => void
    const ctx = vm.createContext({
      disposed: false, selCp: selected, activeBond: { value: 'bond' }, accountScope: () => binding,
      modal: {}, handoffConfirm: (prompt: string) => prompt,
      confirmAction: (_modal: unknown, prompt: string) => {
        assert.ok(prompt.includes('first'))
        return new Promise<boolean>(resolve => { approve = resolve })
      },
      api: { pauseSession: async (id: string) => { calls.push(id); return { ok: true } } },
      message: { success() {}, warning() {} }, reloadDesk: async () => {},
    })
    vm.runInContext(compiled, ctx)
    const pending = ctx.confirmPause()
    if (change === 'peer') selected.value = peer('second')
    if (change === 'binding') binding = 'another'
    approve(true)
    await pending
    assert.deepEqual(calls, change === 'none' ? ['first-session'] : [])
  })
}
