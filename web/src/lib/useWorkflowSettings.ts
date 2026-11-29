import { onBeforeUnmount, onMounted, ref, type Ref } from 'vue'
import type { Resp } from '../api/fields'

type WorkflowState = { available: boolean; can_manage?: boolean; revision: string; base_url: string }
type WorkflowActions<T> = {
  read: (signal: AbortSignal) => Promise<Resp<T>>
  save: (revision: string, signal: AbortSignal) => Promise<Resp<T>>
  fill?: (state: T) => void
  download: () => Promise<void>
  saved: string
  failure: string
  invalid?: string
  downloadError: string
}

export function useWorkflowSettings<T extends WorkflowState>(
  form: { base_url: string; app_key: string }, actions: WorkflowActions<T>,
) {
  const state = ref(null) as Ref<T | null>
  const busy = ref(false), error = ref(''), notice = ref('')
  let disposed = false, controller: AbortController | undefined

  function fill(value: T) {
    state.value = value
    if (actions.fill) actions.fill(value)
    else form.base_url = value.base_url
    form.app_key = ''
  }

  async function act(save = false) {
    if (busy.value || disposed || (save && (!state.value?.available || state.value.can_manage === false))) return
    busy.value = true; error.value = ''; notice.value = ''
    controller = new AbortController()
    const timer = setTimeout(() => controller?.abort(), 20000)
    try {
      const response = save ? await actions.save(state.value?.revision || '', controller.signal) : await actions.read(controller.signal)
      if (disposed) return
      if (!response.ok || !response.data) throw Error(response.hint || actions.invalid || actions.failure)
      fill(response.data)
      if (save) notice.value = actions.saved
    } catch (e) { if (!disposed) error.value = e instanceof Error ? e.message : actions.failure }
    finally { clearTimeout(timer); busy.value = false; form.app_key = '' }
  }
  async function download() {
    error.value = ''
    try { await actions.download() }
    catch (e) { error.value = e instanceof Error ? e.message : actions.downloadError }
  }
  onMounted(() => { void act() })
  onBeforeUnmount(() => { disposed = true; controller?.abort() })
  return { state, busy, error, notice, fill, act, download }
}
