import { createContext, useContext, useMemo, type ReactNode } from 'react'

/** 实例 ID：保留前 3 位与后 3 位，中间以 ****** 打码 */
export function maskInstanceId(value?: string | null): string {
  const s = (value ?? '').trim()
  if (!s) return ''
  if (s.length <= 6) return '*'.repeat(s.length)
  return `${s.slice(0, 3)}******${s.slice(-3)}`
}

/** IP：保留第一个 . 前和最后一个 . 后，中间各位 1:1 用 * 打码 */
export function maskIp(value?: string | null): string {
  const s = (value ?? '').trim()
  if (!s) return ''
  if (s.includes('.')) {
    const parts = s.split('.')
    if (parts.length >= 3) {
      const mid = parts.slice(1, -1).map((seg) => '*'.repeat(seg.length))
      return [parts[0], ...mid, parts[parts.length - 1]].join('.')
    }
    if (parts.length === 2) {
      return `${parts[0]}.${'*'.repeat(parts[1].length)}`
    }
  }
  if (s.includes(':')) {
    const parts = s.split(':')
    if (parts.length >= 3) {
      const mid = parts.slice(1, -1).map((seg) => '*'.repeat(Math.max(1, seg.length)))
      return [parts[0], ...mid, parts[parts.length - 1]].join(':')
    }
  }
  return '*'.repeat(s.length)
}

function maskSingleDomain(raw: string): string {
  const s = raw.trim()
  if (!s) return ''
  const parts = s.split('.')
  if (parts.length >= 3) {
    const mid = parts.slice(1, -1).map((seg) => '*'.repeat(seg.length))
    return [parts[0], ...mid, parts[parts.length - 1]].join('.')
  }
  if (parts.length === 2) {
    const head = parts[0]
    const maskedHead = head.length > 1 ? `${head[0]}${'*'.repeat(head.length - 1)}` : '*'
    return `${maskedHead}.${parts[1]}`
  }
  return '*'.repeat(s.length)
}

/** 域名：保留第一个 . 前和最后一个 . 后，中间各位 1:1 用 * 打码（支持多域名以 、/, 分隔） */
export function maskDomain(value?: string | null): string {
  const s = (value ?? '').trim()
  if (!s) return ''
  if (/[、,]/.test(s)) {
    return s
      .split(/([、,]\s*)/)
      .map((part, idx) => (idx % 2 === 1 ? part : maskSingleDomain(part)))
      .join('')
  }
  return maskSingleDomain(s)
}

const PrivacyContext = createContext<boolean>(false)

export function PrivacyProvider({ masked, children }: { masked: boolean; children: ReactNode }) {
  return <PrivacyContext.Provider value={masked}>{children}</PrivacyContext.Provider>
}

export function useMask() {
  const masked = useContext(PrivacyContext)
  return useMemo(
    () => ({
      masked,
      id: (v?: string | null) => (masked ? maskInstanceId(v) : (v ?? '')),
      ip: (v?: string | null) => (masked ? maskIp(v) : (v ?? '')),
      domain: (v?: string | null) => (masked ? maskDomain(v) : (v ?? '')),
    }),
    [masked],
  )
}
