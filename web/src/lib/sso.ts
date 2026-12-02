/** Portal/dev SSO uses the same ibquote wire contract; raw secrets never leave this module. */
import { ssoSign } from "./md5.ts"

export interface SsoProof { userName: string; nickName: string; ts: string; sign: string }
const FIELDS = ["userName", "nickName", "ts", "sign"] as const
// Erase unrecognized credential hints as well; a malformed portal link must never resume a prior login.
const ERASE = [...FIELDS, "userId", "user_id", "user_name", "nick_name", "timestamp", "md5", "sig", "token", "secret"]

export function createSsoProof(userName: string, nickName: string, secret: string): SsoProof {
  const uid = userName.trim(), name = nickName.trim()
  if (!uid || !name || uid.length > 160 || name.length > 160) throw new Error("请填写有效的 userName 和 nickName（最多160字）")
  if (!secret || secret.length > 4096) throw new Error("请填写有效的约定密钥")
  const ts = String(Math.floor(Date.now() / 1000))
  return { userName: uid, nickName: name, ts, sign: ssoSign(uid, name, ts, secret) }
}

export function consumeSsoLocation(loc: Pick<Location, "pathname" | "search" | "hash"> = location,
  hist: Pick<History, "replaceState"> = history): { present: boolean; proof: SsoProof | null } {
  const query = new URLSearchParams(loc.search)
  const split = loc.hash.indexOf("?")
  const hashPath = split < 0 ? loc.hash : loc.hash.slice(0, split)
  const hashQuery = new URLSearchParams(split < 0 ? "" : loc.hash.slice(split + 1))
  const present = ERASE.some(k => query.has(k) || hashQuery.has(k))
  if (!present) return { present: false, proof: null }
  const [source, other] = query.has("userName") ? [query, hashQuery] : [hashQuery, query]
  const values = FIELDS.map(k => source.get(k)?.trim() ?? "")
  const valid = FIELDS.every((k, i) => values[i] && source.getAll(k).length === 1 && !other.has(k))
    && !ERASE.slice(FIELDS.length).some(k => source.has(k) || other.has(k))
  for (const k of ERASE) { query.delete(k); hashQuery.delete(k) }
  hist.replaceState(null, "", loc.pathname + (query.size ? "?" + query.toString() : "") + hashPath + (hashQuery.size ? "?" + hashQuery.toString() : ""))
  const [userName, nickName, ts, sign] = values
  return { present, proof: valid ? { userName, nickName, ts, sign } : null }
}
