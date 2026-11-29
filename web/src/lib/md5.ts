/**
 * 最小 MD5（UTF-8 字符串 → 小写 hex），供门户 SSO 签名联调。
 * 算法实现为公共域参考实现的精简移植，无第三方依赖。
 */
function utf8Bytes(text: string): Uint8Array {
  // 已发出的签名按 UTF-16 的代理项成对消费，孤立代理项也会使用其后一个码元的低十位。
  const normalized = text.replace(/[\uD800-\uDFFF][\s\S]?/g, pair => {
    const high = pair.charCodeAt(0) & 0x3ff
    const low = pair.charCodeAt(1) & 0x3ff
    return String.fromCodePoint(0x10000 + (high << 10) + low)
  })
  return new TextEncoder().encode(normalized)
}

// Four round schedules from MD5. Word indices repeat modulo 16.
const rounds = [
  { offset: 0, stride: 1, shifts: [7, 12, 17, 22], mix: (b: number, c: number, d: number) => (b & c) | (~b & d) },
  { offset: 1, stride: 5, shifts: [5, 9, 14, 20], mix: (b: number, c: number, d: number) => (b & d) | (c & ~d) },
  { offset: 5, stride: 3, shifts: [4, 11, 16, 23], mix: (b: number, c: number, d: number) => b ^ c ^ d },
  { offset: 0, stride: 7, shifts: [6, 10, 15, 21], mix: (b: number, c: number, d: number) => c ^ (b | ~d) },
]
const constants = Array.from({ length: 64 }, (_, i) => Math.floor(Math.abs(Math.sin(i + 1)) * 2 ** 32))

export function md5(str: string): string {
  const bytes = utf8Bytes(str)
  const n = bytes.length
  const words: number[] = []
  for (let i = 0; i < n; i++) words[i >> 2] |= bytes[i] << ((i % 4) * 8)
  words[n >> 2] |= 0x80 << ((n % 4) * 8)
  const bits = n * 8
  words[(((bits + 64) >>> 9) << 4) + 14] = bits

  let a0 = 1732584193
  let b0 = -271733879
  let c0 = -1732584194
  let d0 = 271733878

  for (let i = 0; i < words.length; i += 16) {
    let a = a0
    let b = b0
    let c = c0
    let d = d0
    let step = 0
    for (const round of rounds) {
      for (let j = 0; j < 16; j++, step++) {
        const word = words[i + ((round.offset + round.stride * j) % 16)] | 0
        const sum = (a + round.mix(b, c, d) + word + constants[step]) | 0
        const shift = round.shifts[j % 4]
        const next = (b + ((sum << shift) | (sum >>> (32 - shift)))) | 0
        a = d
        d = c
        c = b
        b = next
      }
    }

    a0 = (a0 + a) | 0
    b0 = (b0 + b) | 0
    c0 = (c0 + c) | 0
    d0 = (d0 + d) | 0
  }

  const hex = (n: number) => {
    let s = ''
    for (let j = 0; j < 4; j++) s += ((n >> (j * 8)) & 0xff).toString(16).padStart(2, '0')
    return s
  }
  return hex(a0) + hex(b0) + hex(c0) + hex(d0)
}

/** 与后端 auth.sso_sign 一致：md5(userName|nickName|ts|secret) */
export function ssoSign(userName: string, nickName: string, ts: string, secret: string): string {
  return md5(`${userName}|${nickName}|${ts}|${secret}`)
}
