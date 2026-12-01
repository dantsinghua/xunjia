/** 本人登录身份 + 当前采集绑定组成的隔离键;任一字段变化,旧请求、草稿与弹窗都应失效。 */
import { authUserId } from './http'
import { imBoundAccount, type BoundAccount } from './imLink'

export function accountScopeKey(binding: BoundAccount | null | undefined = imBoundAccount.value, userId: string = authUserId()): string {
  return JSON.stringify([userId, binding?.context_id, binding?.workbench_id, binding?.account_uid, binding?.version ?? 0])
}

/** 浏览器需要先接管下载再释放 URL,同步 revoke 会让部分浏览器下载失败。 */
export function saveBlob(blob: Blob, filename: string, revokeAfterMs = 1000): void {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  try {
    document.body.appendChild(link)
    link.click()
  } finally {
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), revokeAfterMs)
  }
}
