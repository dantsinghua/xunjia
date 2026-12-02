import { authFetch, requestJson } from '../lib/http'
import { isDeterministicFailure } from '../lib/polling'
import type { Resp } from './fields'

export function jget<T>(url: string): Promise<T> { return requestJson<T>(url) }
export function writeJson<T>(method: 'POST' | 'PUT', url: string, body: unknown, options?: Pick<RequestInit, 'signal'>): Promise<T> {
  return requestJson<T>(url, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), ...options })
}
export function jpost<T>(url: string, body: unknown): Promise<T> {
  return writeJson<T>('POST', url, body ?? {})
}

/** 失败保留失败语义；空形状仅供调用方安全读取，不能当成服务端真值。 */
export async function result<T>(call: () => Promise<Resp<T>>, empty: T): Promise<Resp<T>> {
  try {
    const r = await call()
    if (r && r.ok === true && r.data != null) return r
    return { ok: false, data: empty, hint: r?.hint || '服务没有返回有效数据', ...(isDeterministicFailure(r) ? {retryable: false} : {}) }
  } catch (e) {
    return { ok: false, data: empty, hint: e instanceof Error ? e.message : '请求失败', ...(isDeterministicFailure(e) ? {retryable: false} : {}) }
  }
}

export async function downloadXlsx(path:string):Promise<{blob:Blob;filename:string}> {
    const r = await authFetch(path, {headers:{Accept:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}})
    if (!r.headers.get('Content-Type')?.split(';')[0].includes('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')) {
      const error = await r.clone().json().catch(() => ({}))
      throw new Error(error.hint || error.detail || '服务端未返回XLSX文件，未下载')
    }
    const disposition = r.headers.get('Content-Disposition') || ''
    const encoded = /filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1]
    const plain = /filename="?([^";]+)"?/i.exec(disposition)?.[1]
    let filename = '询价行情.xlsx'
    try { filename = (encoded ? decodeURIComponent(encoded) : plain) || filename } catch { /* Use the safe default for malformed headers. */ }
    filename = filename.replace(/[\/\\\r\n]/g,'_')
    if (!filename.toLowerCase().endsWith('.xlsx')) filename = '询价行情.xlsx'
    const blob = await r.blob()
    if (!blob.size) throw new Error('服务端返回空文件，未下载')
    return {blob,filename}
}

// 浏览器需要先接管下载再释放 URL。两个工作流各自保留约定的文件名。
export function downloadWorkflowBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
