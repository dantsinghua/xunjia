import assert from 'node:assert/strict'
import test, { type TestContext } from 'node:test'
import { effectScope, nextTick, reactive } from 'vue'
import Modal from '../../src/components/RfqAssignModal.vue'
import { api } from '../../src/api'
import { setImBinding } from '../../src/lib/imLink'

// The developer runner compiles the production setup. All HTTP stays inside this test process.
async function openModal(t: TestContext) {
  const noop = () => {}
  Object.assign(globalThis, {
    window: { innerWidth: 1280 },
    document: { documentElement: { clientWidth: 1280 }, body: { classList: { add: noop, remove: noop }, style: { setProperty: noop, removeProperty: noop } } },
  })
  t.mock.method(globalThis, 'fetch', async () => Response.json({ok: true, data: {org_state: 'empty', contacts: []}}))
  const props = reactive({open: false, bonds: [{code: 'TEST', name: 'Test bond'}]})
  const events: string[] = []
  const scope = effectScope()
  const form = scope.run(() => Modal.setup(props, {expose: noop, emit: (event: string) => events.push(event)}))
  function bind(account: string) { setImBinding({context_id: account, workbench_id: 'test'}, account) }
  function fill() {
    Object.assign(form.drafts.value[0], {our_side:'BUY', uins:['test-peer'], volume_wan:'10', opening_yield_pct:'2', limit_yield_pct:'1.9', step_bp:'1'})
  }
  t.after(async () => {
    props.open = false
    await nextTick()
    scope.stop()
    setImBinding(null, null)
    Reflect.deleteProperty(globalThis, 'window')
    Reflect.deleteProperty(globalThis, 'document')
  })
  bind('first')
  props.open = true
  await nextTick()
  fill()
  return {form, props, fill, bind, events}
}

const rejected = {ok:false, submitted:false, hint:'rejected'}
const accepted = (id: string) => ({ok:true, data:{batch_id:id, commands:[{command_id:id, peer_id:'test-peer', status:'pending'}]}})
const delivered = (id: string) => ({ok:true, data:{cmd_id:id, status:'delivered'}})
const preview = {ok:true, data:{batch_id:'preview', version:1, status:'DRAFT', commands_preview:[{peer_id:'test-peer', text:'synthetic'}]}}

for (const mode of ['direct', 'confirm']) {
  test('reopened modal retains its pending ' + mode + ' lock after the previous request finishes', async t => {
    const {form, props, fill, events} = await openModal(t)
    const older = Promise.withResolvers(), newer = Promise.withResolvers()
    const apiName = mode === 'direct' ? 'imRfqSendDirect' : 'imRfqSend'
    const send = t.mock.method(api, apiName, () => newer.promise)
    send.mock.mockImplementationOnce(() => older.promise)
    t.mock.method(api, 'imRfqPreview', async () => preview)
    const submit = () => mode === 'direct' ? form.sendDirect() : form.confirm()
    if (mode === 'confirm') await form.requestPreview()
    const first = submit()
    props.open = false
    await nextTick()
    props.open = true
    await nextTick()
    fill()
    if (mode === 'confirm') await form.requestPreview()
    const second = submit()
    assert.equal(send.mock.callCount(), 2)
    older.resolve(accepted('preview'))
    await first
    assert.equal(form.sending.value, true)
    await submit()
    assert.equal(send.mock.callCount(), 2)
    assert.deepEqual(events, [])
    newer.resolve(rejected)
    await second
    assert.equal(form.sending.value, false)
    assert.equal(form.editingLocked.value, false)
    assert.equal(form.formError.value, 'rejected')
  })
}

test('an old receipt failure after an account change leaves the new form intact', async t => {
  const {form, bind, events} = await openModal(t)
  t.mock.method(api, 'imRfqSendDirect', async () => accepted('old'))
  const receipt = Promise.withResolvers()
  t.mock.method(api, 'imReceipt', () => receipt.promise)
  await form.sendDirect()
  const poll = form.pollSubmission()
  bind('second')
  receipt.reject(new Error('outdated receipt'))
  await poll
  assert.equal(form.formError.value, '')
  assert.equal(form.submission.value, null)
  assert.deepEqual(events, ['pending'])
})

test('a new batch can poll while the previous account receipt is pending', async t => {
  const {form, bind, fill, events} = await openModal(t)
  const send = t.mock.method(api, 'imRfqSendDirect', async () => accepted('new'))
  send.mock.mockImplementationOnce(async () => accepted('old'))
  const older = Promise.withResolvers(), newer = Promise.withResolvers()
  const poll = t.mock.method(api, 'imReceipt', () => newer.promise)
  poll.mock.mockImplementationOnce(() => older.promise)
  await form.sendDirect()
  const first = form.pollSubmission()
  bind('second')
  fill()
  await form.sendDirect()
  const second = form.pollSubmission()
  assert.equal(poll.mock.callCount(), 2)
  older.resolve(delivered('old'))
  await first
  await form.pollSubmission()
  assert.equal(poll.mock.callCount(), 2)
  assert.deepEqual(events, ['pending', 'pending'])
  newer.resolve(delivered('new'))
  await second
  assert.deepEqual(events, ['pending', 'pending', 'sent'])
})

test('only the current preview controls its own busy state', async t => {
  const {form, bind, fill} = await openModal(t)
  const older = Promise.withResolvers(), newer = Promise.withResolvers()
  const read = t.mock.method(api, 'imRfqPreview', () => newer.promise)
  read.mock.mockImplementationOnce(() => older.promise)
  const first = form.requestPreview()
  bind('second')
  fill()
  const second = form.requestPreview()
  assert.equal(read.mock.callCount(), 2)
  older.reject(new Error('outdated preview'))
  await first
  assert.equal(form.previewBusy.value, true)
  assert.equal(form.formError.value, '')
  newer.resolve(preview)
  await second
  assert.equal(form.previewBusy.value, false)
  assert.equal(form.preview.value?.batch_id, 'preview')
})

test('a failed receipt on the active batch can be polled again', async t => {
  const {form, events} = await openModal(t)
  t.mock.method(api, 'imRfqSendDirect', async () => accepted('active'))
  const read = t.mock.method(api, 'imReceipt', async () => delivered('active'))
  read.mock.mockImplementationOnce(async () => { throw new Error('temporary failure') })
  await form.sendDirect()
  await form.pollSubmission()
  assert.equal(form.formError.value, 'temporary failure')
  assert.deepEqual(events, ['pending'])
  await form.pollSubmission()
  assert.equal(form.submission.value.commands[0].status, 'sent')
  assert.deepEqual(events, ['pending', 'sent'])
})

test('an external strategy update retains the active account submission lock', async t => {
  const {form, props, events} = await openModal(t)
  const pending = Promise.withResolvers()
  const send = t.mock.method(api, 'imRfqSendDirect', () => pending.promise)
  const first = form.sendDirect()
  props.strategy = {strict: true}
  assert.equal(form.sending.value, true)
  await form.sendDirect()
  assert.equal(send.mock.callCount(), 1)
  pending.resolve(accepted('older-policy'))
  await first
  assert.equal(form.sending.value, false)
  assert.deepEqual(events, [])
})
